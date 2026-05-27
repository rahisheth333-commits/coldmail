# coldmail

Autonomous cold-email outreach pipeline. Discovers leads per service (Gemini-driven ICP prompts + static targets list), verifies emails via MX records, writes personalized emails with Gemini, and sends/follows-up via Gmail.

## Setup

```bash
pip install -r requirements.txt
cp .env.example .env   # then fill in GEMINI_API_KEY, GMAIL_ADDRESS, GMAIL_APP_PASSWORD
```

## Usage

```bash
python main.py service list                  # see configured services
python main.py portfolio add                 # add a portfolio entry
python main.py find-daily                    # find verified leads for every enabled service
python main.py send                          # send initial emails (respects daily cap)
python main.py run                           # full cycle: replies + initials + follow-ups
python main.py status                        # counts by status
```
