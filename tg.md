# 🤖 Gmail Forwarding Bot for Telegram & Web

**Free • Open Source • Telegram + Web Dashboard**

Manage authorized Gmail accounts through Telegram and a modern Web Dashboard with a simple, unified workflow. Admins can approve users, assign specific emails, set expiry dates, and let users view forwarded messages without giving anyone unrestricted access.

---

## ✅ What it does

- 👥 **Bi-Directional Auto-Approval**: Approved Telegram users automatically gain access on the Web dashboard, and approved Web users linking their Telegram ID get instant bot approval.
- 📧 **Combined Email Management**: Linked accounts appear as a single unified button (`👤 TG Name • 🌐 Web Username`) in Telegram's Email Management panel, eliminating duplicates.
- 📬 **Granular Email Assignments**: Assign specific email accounts individually or in bulk with custom expiry dates.
- 🔐 **Shared Permission & Expiry Pool**: Expiries and email access update in real time across both Telegram and the Web.
- 🌐 **Full-Featured Web Dashboard**: Responsive dark/light theme web interface with calendar expiries, self-service email viewer, and administrative tools.
- ⚡ **Low-Memory Architecture**: Optimized for Railway with process memory caps (`MALLOC_ARENA_MAX=2`), attachment payload bypass, and SQLite WAL zero-lock concurrency.
- 🔌 **Authenticated REST API**: Secure token-based API endpoints for external automation and custom integrations.
- 💾 **Data Safety & Backups**: Automated ZIP backups, health checkups, and security audit logs.

---

## 🛡️ Admin features

- **Email Management Panel**: View and manage assigned emails for Telegram users, Web users, and combined accounts in one view.
- **Bi-Directional Expiry Controls**: Set, edit, or extend expiries with quick presets (`+30d`, `+60d`, `+90d`).
- **Sub-Admin Delegation**: Super-admin can grant role permissions and assign manageable user scopes.
- **Global Search**: Search users and emails seamlessly across both Telegram and Web databases.
- **Registration Safeguards**: Toggle open registration via `ALLOW_PUBLIC_REGISTRATION=false` and enforce password complexity.

---

## 🌐 Web interface

- Access your dashboard via browser (`http://localhost:5000` or deployed URL).
- Manage users, permissions, and email assignments with instant feedback.
- Link your Telegram ID in **Profile** for seamless bi-directional synchronization.

---

## 🔒 Privacy and responsible use

Use this bot only with Gmail accounts and messages that you own or are explicitly authorized to manage. Never share your Gmail password, bot token, API keys, or environment variables publicly.

**Self-host it, control access, and keep your email workflow organized.**