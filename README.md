# YUVI

Discord bot and FastAPI backend service for Reinforce Club SST. Handles Google account authentication (@sst.scaler.com), role assignment, and a Firestore-synchronized support ticket and project management system.

## Deployment & Architecture

YUVI runs on the club VPS (`yuvi.service`, managed via `uv run main.py`) alongside `reinforce-api.service` (`Reinforce-Student-Dashboard/server`) and shares Firestore (`reinforce-sst-bfda8`) and `BOT_INTERNAL_SECRET`. For cross-service schemas and contracts, see [`docs/DATA_CONTRACT.md`](https://github.com/Reinforce-SST/Reinforce-Student-Dashboard/blob/main/docs/DATA_CONTRACT.md) and [`docs/ARCHITECTURE.md`](https://github.com/Reinforce-SST/Reinforce-Student-Dashboard/blob/main/docs/ARCHITECTURE.md).

---

## Project Structure

```text
YUVI/
├── cogs/
│   ├── auth.py               # Authentication slash commands, /whois, /unlink
│   ├── deploy.py             # Admin VPS deployment command (/deploy)
│   ├── ideas.py              # Idea Jar slash commands (/idea ...)
│   ├── leaderboard.py        # Merit leaderboard command (/leaderboard)
│   └── tickets.py            # Ticket panel, thread lifecycle, /cleanup threads & chat sync
├── models/
│   ├── __init__.py
│   ├── idea.py               # Idea Jar schema & Firestore serialization
│   └── ticket.py             # Ticket schemas, status enums & Firestore serialization
├── utils/
│   ├── __init__.py
│   ├── api_client.py         # Async HTTP client for Reinforce Dashboard API
│   ├── auth_links.py         # One-time verification link tokens & canonical UID lookup
│   ├── discord_queue.py      # Rate-limit-aware Discord action & DM queues
│   ├── firestore_client.py   # Shared Firestore client initializer
│   ├── idea_manager.py       # Idea Jar Firestore/API CRUD
│   ├── ticket_manager.py     # Async database CRUD for tickets & messages
│   ├── transcript_generator.py # Formats chat history into text transcripts
│   └── user_manager.py       # User profile lookups, admin checks, and unlinking
├── views/
│   ├── __init__.py
│   ├── idea_views.py         # Persistent Idea Jar panel & submission modals
│   ├── ticket_panel.py       # Persistent category dropdown view
│   ├── ticket_modals.py      # Category-specific intake modals
│   └── ticket_controls.py    # Thread controls (claim, add member, close, transcript)
├── server.py                 # FastAPI application, lifecycle manager & internal webhooks
├── yuvi_bot.py               # Custom commands.Bot subclass
├── main.py                   # Uvicorn entry point
└── pyproject.toml            # Dependencies and project metadata
```

---

## Member Authentication

### Workflow
1. A user triggers `/auth`, `/login`, or clicks the button on the `/setup-auth` verification panel.
2. The bot creates a private one-time proof from the Discord interaction. Existing members can repeat this flow to retry role assignment.
3. The bot returns an ephemeral link button, valid for ten minutes, pointing to:
   ```text
   {FRONTEND_AUTH_URL}#link_token={private_one_time_token}
   ```
4. The user completes Google OAuth with their `@sst.scaler.com` account on the frontend.
5. The main backend validates the Firebase token, verified email domain, one-time proof, and duplicate accounts, then atomically updates the profile in Firestore under `users/{uid}` (with `discord_id`), and issues a POST request to YUVI's internal webhook.
6. YUVI assigns the verified role to the user and sends a confirmation DM.

```mermaid
sequenceDiagram
    autonumber
    actor User as Discord User
    participant Bot as YUVI Bot
    participant Web as Frontend Portal
    participant API as Main Backend Server
    participant DB as Firestore
    participant Server as YUVI FastAPI Webhook

    User->>Bot: /auth or panel button
    Bot->>DB: Create hashed proof in discord_link_tokens
    Bot-->>User: Ephemeral link: FRONTEND_AUTH_URL#link_token=...

    User->>Web: Complete Google SSO (@sst.scaler.com)
    Web->>API: Submit Firebase ID token + link_token
    API->>API: Verify token & @sst.scaler.com domain
    API->>DB: Store user document
    API->>Server: POST /internal/verify-success
    Server->>Bot: Grant Verified Member role & DM user
    Server-->>API: 200 OK
```

### Webhook Specification

- **Endpoint**: `POST /internal/verify-success`
- **Headers**: `X-Internal-Secret: <string>` (required; missing server configuration fails closed)
- **Body**:
  ```json
  {
    "discord_id": "123456789012345678",
    "email": "student@sst.scaler.com",
    "name": "Full Name"
  }
  ```
- **Response**:
  ```json
  {
    "success": true,
    "discord_id": "123456789012345678",
    "email": "student@sst.scaler.com",
    "role_granted": "Verified Member",
    "role_assigned": true
  }
  ```

---

## Ticket & SPG System

Tickets are stored in Firestore under `tickets/{ticket_id}` and conversations are recorded in `tickets/{ticket_id}/messages/{message_id}` in real time. This keeps Discord threads and the web dashboard in sync.

The dashboard bridge accepts the following internal endpoints (all require `X-Internal-Secret` matching `BOT_INTERNAL_SECRET`; `/internal/tickets/*` aliases are also supported):
- `POST /internal/verify-success` — Grants Verified (and optional Kickoff) role and sends confirmation DM.
- `POST /internal/unlink-discord` — Strips Verified and Kickoff roles when a member unlinks on the Dashboard.
- `POST /tickets/create-thread` — Creates a private Discord thread for a dashboard-opened ticket (reserves the ticket before calling Discord to prevent duplicates).
- `POST /tickets/relay-message` — Relays a dashboard message to its linked Discord thread.
- `POST /tickets/status-sync` — Archives & locks the thread on `closed`/`resolved`, and unarchives & unlocks on `open`/`in_progress`.
- `POST /tickets/notify-admin` — Posts new-ticket alerts to `ADMIN_NOTIFICATIONS_CHANNEL_ID`.

### Categories & Modals

| Category | Purpose | Modal Fields |
|---|---|---|
| **SPG Registration / Modification** | Register or update a Student Project Group | Project Name & Track, Team Leader UID (mandatory), Team Member UIDs (optional, newline-separated, up to 6), Duration (in days), Report Frequency (in days) |
| **Resource Request** | Request compute/GPU, hardware, API credits, mentorship | Project Name, Resources Needed, Progress Proof Links, Justification |
| **Support & Inquiries** | General questions regarding club tracks, events, activities | Subject, Details |
| **Idea Jar & Suggestions** | Propose ideas for others to build or general club feedback | Idea Title, Track, Learning Objectives & Description |
| **Report Issue / Misconduct** | Confidential reports for rule violations or disputes | Incident Summary, Confidential Details |
| **General / Misc** | Miscellaneous requests | Subject, Details |

---

## Commands Reference

### Authentication Commands
- `/setup-auth [channel]`: Deploys the persistent verification panel with a click-to-verify button. (Admin)
- `/auth` (or `/login`): Sends an ephemeral login link to the user.
- `/whois <member>`: Displays linked Google account information from Firestore. (Admin)
- `/whois-email <email>`: Looks up which Discord ID is linked to a given student email. (Admin)
- `/unlink <member>`: Deletes the user's Firestore record and strips their verified role. (Admin)

### Ticket Commands
- `/setup-tickets [channel]`: Deploys the ticket creation panel with the category dropdown. (Admin)
- `/ticket close [reason]`: Closes the ticket, archives the thread, and generates a transcript.
- `/ticket claim`: Assigns the current ticket to the executing admin/lead.
- `/ticket add <member>`: Adds another member to the private ticket thread.
- `/ticket remove <member>`: Removes a member from the private ticket thread.
- `/ticket transcript`: Exports and sends the full text transcript of the active ticket.
- `/ticket info`: Displays database metadata for the active ticket.
- `/ticket list [status] [category]`: Lists tickets matching filter criteria from Firestore. (Admin)
- `/cleanup threads`: Deletes Discord threads for closed/resolved tickets and clears their stale `thread_id`/`discord_meta` in Firestore. (Admin)

### Leaderboard & Ops Commands
- `/leaderboard [track]`: Displays top 20 club members and the caller's rank.
- `/deploy [service] [branch]`: Triggers VPS deployment for `api`, `yuvi`, or `both`. (Admin + `DEPLOY_ALLOWED_USER_IDS`)

### Idea Jar Commands
- `/setup-ideajar [channel]`: Deploys the persistent Idea Jar panel with "Get Random Idea" and "Submit an Idea" buttons. (Admin)
- `/idea get <idea_id>`: Displays full details of an idea by its unique ID.
- `/idea random [track] [difficulty]`: Pulls a random approved project idea from the Idea Jar.
- `/idea list [track] [status]`: Lists ideas matching filter criteria.
- `/idea approve <idea_id>`: Approves a submitted user idea. (Admin)
- `/idea delete <idea_id>`: Deletes an idea from the database. (Admin)

---

## Setup & Execution

### 1. Environment Configuration
Copy `.env.example` to `.env` and configure the values:

```bash
cp .env.example .env
```

Key variables:
- `DISCORD_TOKEN`: Discord Bot Token.
- `GUILD_ID`: Target Discord server ID.
- `VERIFIED_ROLE_ID`: Role ID to assign upon successful authentication.
- `KICKOFF_ROLE_ID`: Optional kickoff/orientation role ID assigned alongside verified role.
- `ASSIGN_KICKOFF_ROLE`: Set `false` to disable granting the kickoff role during orientation.
- `SYNC_NICKNAME_ON_VERIFY`: Set `true` to automatically change user nickname to their DB full name on verification (default `true`).
- `FRONTEND_AUTH_URL`: Base URL for the frontend Google auth page.
- `TICKETS_CHANNEL_ID`: Channel where private ticket threads are opened.
- `ADMIN_ROLE_ID` / `SUPPORT_ROLE_ID`: Staff role IDs for alerts and ticket management.
- `TRANSCRIPTS_CHANNEL_ID`: Channel ID to upload transcripts upon ticket closure.
- `BOT_INTERNAL_SECRET`: Required shared secret for the `/internal/verify-success` webhook.
- `GOOGLE_APPLICATION_CREDENTIALS`: Path to Firebase service account JSON.

### 2. Running the Application
Start the Uvicorn server (which concurrently manages the FastAPI endpoints and Discord bot):

```bash
python main.py
```

Or run directly with Uvicorn:
```bash
uvicorn server:app --host 0.0.0.0 --port 8000
```

## Coordinated secure-link rollout

Deploy with the matching Dashboard API/web PR; `FRONTEND_AUTH_URL` must point to
the Next.js `web/` `/auth` page, not the legacy client. Old numeric-ID links no
longer establish ownership. Existing members run `/auth` again to receive proof.

`discord_link_tokens/{sha256(token)}` stores `discord_id`, native timestamp
`issued_at`, native timestamp `expires_at` (ten minutes), and `consumed_by: null`.
The API consumes it transactionally, adding `consumed_by` (Firebase UID), `email`,
and `consumed_at`, and sets `discord_link_version: 1` on the canonical `users/{uid}`
record. The webhook checks the record as well as the shared secret.
Client Firestore rules must deny access to this collection and writes to user
records. Optional TTL on `expires_at` is for cleanup; the API checks expiry itself.

Deploy the Dashboard API/web first, then this bot in the same change window.
Configure the same `BOT_INTERNAL_SECRET` on both backends and a reachable
`YUVI_BOT_URL` on Dashboard. Missing roles, permissions, service outages, and
conflicting old links need operator attention; retries never claim a role that
was not assigned. Repeating a successful callback does not send another DM.

Run `uv run python -m unittest discover -s tests -v` before deployment. Tests use
external-service doubles and never connect to the production database or gateway.
A real Google sign-in, Discord role grant, and linked ticket read must be checked
on the deployed pair before announcing readiness to members.
