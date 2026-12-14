"""Windows UI Automation (UIA) tree extractor via .NET UIAutomationClient."""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from typing import Optional


@dataclass
class UIElement:
    id: int
    name: str
    control_type: str
    automation_id: str
    rect: tuple[int, int, int, int]
    center: tuple[int, int]
    is_enabled: bool

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "control_type": self.control_type,
            "automation_id": self.automation_id,
            "rect": list(self.rect),
            "center": list(self.center),
            "is_enabled": self.is_enabled,
        }


_PS_UIA_SCRIPT = r"""
param([int64]$Hwnd = 0, [int]$MaxElements = 60)
$ErrorActionPreference = 'SilentlyContinue'
Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes

$root = $null
if ($Hwnd -gt 0) {
    $root = [System.Windows.Automation.AutomationElement]::FromHandle([IntPtr]$Hwnd)
}
if ($null -eq $root) {
    $fg = Add-Type -MemberDefinition '[DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();' -Name 'Win32UIA' -Namespace 'Native' -PassThru
    $h = $fg::GetForegroundWindow()
    if ($h -ne [IntPtr]::Zero) {
        $root = [System.Windows.Automation.AutomationElement]::FromHandle($h)
    }
}
if ($null -eq $root) { Write-Output '[]'; exit 0 }

$interactiveTypes = @(
    'Button', 'Edit', 'CheckBox', 'RadioButton', 'ComboBox',
    'MenuItem', 'TabItem', 'ListItem', 'TreeItem', 'Hyperlink', 'Document'
)

$sw = [System.Diagnostics.Stopwatch]::StartNew()
$walker = [System.Windows.Automation.TreeWalker]::ControlViewWalker
$queue = New-Object System.Collections.Queue

# Prioritize web Document subtree (Chrome/Edge/Electron) FIRST so page buttons aren't crowded out by browser tabs
$docEl = $null
try {
    $docCond = New-Object System.Windows.Automation.PropertyCondition(
        [System.Windows.Automation.AutomationElement]::ControlTypeProperty,
        [System.Windows.Automation.ControlType]::Document
    )
    $docEl = $root.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $docCond)
    if ($null -ne $docEl) {
        $queue.Enqueue(@($docEl, 0))
    }
} catch { }
$queue.Enqueue(@($root, 0))

$results = New-Object System.Collections.Generic.List[object]
$seenKeys = New-Object System.Collections.Generic.HashSet[string]
$id = 1
$visited = 0

while ($queue.Count -gt 0 -and $results.Count -lt $MaxElements -and $visited -lt 1100 -and $sw.ElapsedMilliseconds -lt 2400) {
    $pair = $queue.Dequeue()
    $el = $pair[0]
    $depth = $pair[1]
    $visited++

    try {
        $cur = $el.Current
        $rect = $cur.BoundingRectangle
        $ctype = $cur.ControlType.ProgrammaticName -replace '^ControlType\.', ''
        $name = if ($cur.Name) { $cur.Name.Trim() } else { '' }
        $aid = if ($cur.AutomationId) { $cur.AutomationId.Trim() } else { '' }

        $hasArea = (-not [double]::IsInfinity($rect.Width)) -and ($rect.Width -ge 6) -and ($rect.Height -ge 6)
        $isInteractive = $interactiveTypes -contains $ctype

        if ($hasArea -and (-not $cur.IsOffscreen) -and $isInteractive) {
            if ($name -ne '' -or $aid -ne '' -or $ctype -eq 'Edit' -or $ctype -eq 'Document') {
                $l = [int][Math]::Round($rect.Left)
                $t = [int][Math]::Round($rect.Top)
                $r = [int][Math]::Round($rect.Right)
                $b = [int][Math]::Round($rect.Bottom)
                $dedupKey = "$ctype|$name|$l|$t|$r|$b"
                if ($seenKeys.Add($dedupKey)) {
                    $cx = [int][Math]::Round(($l + $r) / 2)
                    $cy = [int][Math]::Round(($t + $b) / 2)
                    $results.Add([PSCustomObject]@{
                        id = $id
                        name = $name.Substring(0, [Math]::Min($name.Length, 80))
                        control_type = $ctype
                        automation_id = $aid.Substring(0, [Math]::Min($aid.Length, 50))
                        rect = @($l, $t, $r, $b)
                        center = @($cx, $cy)
                        is_enabled = [bool]$cur.IsEnabled
                    })
                    $id++
                }
            }
        }

        if ($depth -lt 10) {
            $child = $walker.GetFirstChild($el)
            $childCount = 0
            while ($null -ne $child -and $childCount -lt 75) {
                $queue.Enqueue(@($child, ($depth + 1)))
                $child = $walker.GetNextSibling($child)
                $childCount++
            }
        }
    } catch { }
}

ConvertTo-Json -InputObject $results -Compress -Depth 4
"""


def inspect_active_ui(
    hwnd: Optional[int] = None,
    max_elements: int = 60,
    timeout_seconds: float = 2.8,
) -> list[UIElement]:
    """Return interactive UI elements from the foreground or specified window."""
    cmd = [
        "powershell",
        "-NoProfile",
        "-NonInteractive",
        "-Command",
        _PS_UIA_SCRIPT,
    ]
    if hwnd:
        # Inject arguments directly before script execution by invoking scriptblock
        wrapped = f"& {{\n{_PS_UIA_SCRIPT}\n}} -Hwnd {int(hwnd)} -MaxElements {int(max_elements)}"
    else:
        wrapped = f"& {{\n{_PS_UIA_SCRIPT}\n}} -MaxElements {int(max_elements)}"

    cmd[-1] = wrapped
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (subprocess.TimeoutExpired, OSError):
        return []

    raw = (proc.stdout or "").strip()
    if not raw or raw == "[]":
        return []
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return []
    if isinstance(parsed, dict):
        parsed = [parsed]

    elements: list[UIElement] = []
    for item in parsed:
        try:
            rect = item["rect"]
            center = item["center"]
            elements.append(
                UIElement(
                    id=int(item["id"]),
                    name=str(item.get("name", "")),
                    control_type=str(item.get("control_type", "")),
                    automation_id=str(item.get("automation_id", "")),
                    rect=(int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3])),
                    center=(int(center[0]), int(center[1])),
                    is_enabled=bool(item.get("is_enabled", True)),
                )
            )
        except Exception:
            continue
    return elements
