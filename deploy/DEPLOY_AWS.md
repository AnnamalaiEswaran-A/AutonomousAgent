# Deploying to AWS (Multi-User + Mobile)

## Overview
- **Auth & Isolation:** Every new user registers/logs in at `/login` (desktop or mobile browser). Profiles, resumes, Playwright browser sessions (`data/browser_profiles/<user_id>`), applied jobs, HR emails, and referrals are isolated by `user_id`.
- **Mobile LinkedIn/Naukri Sign-In:** Mobile users tap **Connect LinkedIn** / **Connect Naukri** in Job Hunter to log in through the in-app remote Chromium preview and save cookies to their isolated profile.

## 1. Launch an AWS EC2 Instance
- **AMI:** Ubuntu 24.04 LTS (`t3.medium` or `t3.small` recommended for Chromium + FastAPI)
- **Storage:** 20–30 GB gp3 EBS
- **Security Group Inbound Rules:**
  - `22` (SSH from your IP)
  - `80` (HTTP) and `443` (HTTPS from `0.0.0.0/0`)

## 2. Deploy on EC2
SSH into your instance and run:
```bash
git clone <YOUR_GITHUB_REPO_URL> ~/AutonomousAgent
cd ~/AutonomousAgent
cp .env.example .env
# Edit .env and add your AI_PROVIDER, AI_BASE_URL, AI_API_KEY, AI_MODEL
nano .env
bash deploy/aws_ec2_setup.sh
```

## 3. Enable HTTPS (Recommended for Mobile Cookies & WebSockets)
Point a domain/subdomain to your EC2 Elastic IP and run Certbot:
```bash
sudo apt-get install -y certbot python3-certbot-nginx
sudo certbot --nginx -d your-domain.com
```
Users can now open `https://your-domain.com/login` directly on any mobile phone, create an account, upload their resume, connect LinkedIn/Naukri, and run Job Hunter 24/7.
