# Pulse-Check API

# Pulse Check API

![Tests](https://github.com/YOUR_GITHUB_USERNAME/YOUR_REPOSITORY/actions/workflows/tests.yml/badge.svg)

A small FastAPI service that acts as a **dead man's switch**. A device registers a monitor and must send heartbeats before its timeout expires. If it does not, the service marks it down and logs an alert.

## Architecture

```mermaid
flowchart TD
    A[Register monitor] --> S[(SQLite)]
    S --> B[Start or restore countdown]
    B --> C{What happens first?}
    C -->|Heartbeat| D[Cancel old countdown]
    D --> S
    S --> B
    C -->|Pause| E[Cancel countdown and set paused]
    E -->|Heartbeat| B
    C -->|Timeout expires| F[Set status to down]
    F --> G[Log JSON alert]
    G --> H[Send Gmail alert, up to 3 attempts]
    H --> S
```

Each monitor is saved in SQLite and its active countdown is an `asyncio` task. A heartbeat cancels the existing task and creates a new one, while pause cancels it without starting another. On startup, the service reloads saved monitors and resumes their timers from the stored deadlines.
