# 📗 User Guide — Coach Web

**Audience:** @fpittelo (Athlete & Product Owner)  
**Last updated:** 2026-11-21

---

## 🚀 Getting Started

### What You Need

1. **The Coach MCP server running** — either locally or on a remote host
2. **A GitHub Personal Access Token** — with `repo:read` scope (for fetching training plans)
3. **Your browser** — that's it, no plugins, no extensions

### First Launch

```bash
# Make sure the Coach MCP server is running
# (in the coach repo):
# docker run -d --rm -p 8000:8000 -e MCP_TRANSPORT=streamable_http -e INTERVALS_API_KEY=xxx ghcr.io/fpittelo/coach:latest

# Start Coach Web (FastAPI + uvicorn, binds APP_PORT — default 8000)
uv run coach-web
```

**What you see on arrival (landing page):** an unauthenticated visit to
[http://localhost:8000](http://localhost:8000) now presents a **landing page** —
the product pitch (weekly plan proposals, human approval gates, encrypted
post-session debriefs) plus a single **Sign in** button. The chat console is no
longer shown to visitors without a session.

**Signing in:** click **Sign in** → you are redirected to Google (OIDC) → after
consent you land back on the console. In dev/qa lanes (`AUTH_ENABLED=false`) the
route skips the landing page and serves the console directly, exactly as before.

When you use the avatar menu to **sign out**, you land back on the landing page —
ready to sign in again.

---

## 📊 Dashboard — The Readiness Cockpit

The main dashboard shows your live readiness metrics from Intervals.icu, fetched through the Coach MCP server.

### Metric Cards

| Card | What it means | Good range |
|:---|:---|:---|
| **FTP** | Your current cycling Functional Threshold Power | Your baseline (e.g., 226 W) |
| **Resting HR** | Morning resting heart rate | Lower = better recovery |
| **HRV (rMSSD)** | Heart rate variability | Higher = more ready |
| **Sleep** | Last night's sleep duration | 7.5–9.0 h |
| **CTL (Fitness)** | 42-day chronic training load | Trending up over time |
| **ATL (Fatigue)** | 7-day acute training load | Watch for spikes |
| **TSB (Form)** | CTL minus ATL | -10 to +10 = productive |

### Trend Charts

- **42-day fitness trend** (CTL) — shows your aerobic engine growing over time
- **7-day fatigue trend** (ATL) — shows how loaded your current week is
- **Form battery** (TSB) — shows whether you're in a building zone (negative) or tapering zone (positive)

---

## 📋 Weekly Training Plans

The **Plans** tab shows your last 5 training weeks + the current week.

### How It Works

1. The app fetches issues from the `fpittelo/coach` repository with labels `agent::coach` and `type::task`
2. Each issue is a weekly microcycle plan with:
   - Daily sessions (Zwift cycling, kettlebell strength, or rest)
   - Explicit wattage for every interval (HOME Rule #6 — no % FTP)
   - Duration, planned load (TSS), and Intervals.icu event IDs
   - Execution tracking checklists
3. The plans are rendered as native markdown — just like reading them on GitHub, but with a cleaner layout

### Navigating Plans

- **Most recent first** — current week at the top
- **Expandable sections** — click to expand each day's detailed structure
- **Color-coded sessions** — cycling (red), kettlebell (green), rest (gray)

---

## 💬 Chat with Your Coach

The **Chat** view lets you talk to the Coach MCP server through the Coach Web console.

- Type a question (e.g., "What's my current FTP?")
- The app calls the Coach MCP server over the MCP protocol
- The response is rendered in the chat window

**Data grounding:** the coach verifies your live Intervals.icu data (served by the Intervals.icu
MCP server) before answering athlete-specific questions, reuses data already fetched in the
conversation instead of re-fetching it, and tells you plainly when data could not be retrieved
rather than guessing. General coaching advice is kept separate from your verified data.

### Direct calendar edits

You can also edit your Intervals.icu calendar in the same conversation — no approval card for
single-event changes:

- **Create** — "Add a 90-minute sweet-spot workout on Thursday."
- **Update** — "Move Thursday's threshold session to Friday and keep the watts."
- **Delete** — "Delete the duplicate event on Saturday."

The coach verifies the target event first, then calls exactly one of the three authorized event
tools. Structured workouts are written as Intervals.icu workout DSL with **explicit Watts**
(for example `- 12m 200w 85rpm`) in `workout_doc`; prose stays in `description`. If you ask a
hypothetical question ("what if I moved…"), the coach clarifies before changing anything. Weekly and
season plans still use the review/approve cards. Guardrails: at most seven calendar mutations per
turn, update/delete only after a same-turn event lookup, and a prose-only update must resend the
workout DSL (or pass an empty `workout_doc`) so the compiled ERG steps are never erased
([MADR-0034](adr/0034-direct-conversational-calendar-writes.md)).

### Built-in methodology vs. editable standing preferences

The **built-in coaching methodology** (the core system prompt) is fixed — it is not editable in
the UI and always anchors every reply. On top of it, your preferences are yours to edit in
**Settings**, organized into four sections: **Training Goals**, **Coach Style**,
**Training Schedule & Habits**, and **Data & Privacy**.

- **Coach Style → Coaching approach** — free text (capped at 1500 characters) describing your
  coaching style and philosophy: how the coach should guide you.
- **Coach Style → Verbosity / Tone** — optional segmented controls; leave them on *Default
  (unset)* to apply no directive.
- **Training Schedule & Habits → Environment preference** — indoor first / outdoor first / mixed,
  stored as a fixed value the server maps to a directive.
- **Training Schedule & Habits → Schedule & session habits** — short logistical habits (rest
  days, session format, trainer habits), capped at 1000 characters. Medical conditions and health
  data do not belong here.

These preferences are stored locally and sent to OpenRouter on every turn (the disclosure in the
modal states this). Nothing is persisted until you click **Save preferences** in the section you
edited — both **Coach Style** and **Training Schedule & Habits** save the same full set of
preferences. **Reset to Coach defaults** resets coaching style and weekly habits; it does not
change goals or memory.

**Use example schedule** pre-fills a starter template — Monday and Wednesday rest days, a natural
self-selected cadence (no high-RPM spin drills), and a mix of Zwift sessions (workouts, races,
Fondos, RoboPacers) with Kettlebell strength — plus the *indoor first* environment. Review and
tweak it, then **Save preferences**; if the textarea already contains text, the action asks for
confirmation before replacing it, so your edits are never clobbered silently.

---

## 🔄 Refreshing Data

All data is cached for 60 seconds (TTL). To force a refresh, reload the page in your browser
(F5 / ⌘R); otherwise data refreshes after the cache TTL expires.

---

## 🐳 Docker Deployment

See the [Admin Guide](admin_guide.md) for Docker and CI/CD deployment instructions.

---

## ❓ Troubleshooting

| Problem | Solution |
|:---|:---|
| **Dashboard shows blank cards** | Check that the Coach MCP server is running at `COACH_MCP_URL` |
| **Plans tab is empty** | Plan storage is local and durable (encrypted SQLite + GCS snapshots, MADR-0032) — check the agent produced and you approved a plan; the retired GitHub plan-issue source no longer feeds this tab |
| **Chat doesn't respond** | Ensure the MCP server is running with `MCP_TRANSPORT=streamable_http` |
| **Charts not rendering** | Refresh the page; Plotly requires a modern browser (Chrome, Firefox, Safari, Edge) |

---

_Last updated: 2026-09-05_