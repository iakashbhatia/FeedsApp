# Feed notifier

Sends a push notification to your phone when an RSS or Atom feed gets a new item.
It runs on GitHub Actions four times a day and delivers through the free
[ntfy](https://ntfy.sh) app, so there is no server to run.

Out of the box it watches:

- **AWS News Blog**: `https://aws.amazon.com/blogs/aws/feed/`
- **AWS What's New**: `https://aws.amazon.com/about-aws/whats-new/recent/feed/`

## Set up

1. **Get the ntfy app** (App Store or Google Play). Tap **+** and subscribe to a
   topic name that is long and hard to guess, for example `feeds-` followed by 20
   random characters. Anyone who knows the topic name can read or send to it, so
   treat it like a password.
2. **Put these files in a GitHub repo** (private is fine), on the default branch.
3. **Add the topic as a secret.** In the repo: Settings > Secrets and variables >
   Actions > New repository secret. Name it `NTFY_TOPIC` and paste the topic name.
4. **Run it once.** Actions tab > Check feeds > Run workflow. Within a minute you
   should get one "Now watching ..." notification per feed.

**Not getting anything?** Actions tab > Check feeds > Run workflow > tick **Only
send a test notification**. If that run is green but your phone shows nothing,
the server has the message, so the gap is on the phone: the ntfy app must be
subscribed to exactly the topic saved as `NTFY_TOPIC` (on the default ntfy.sh
server), and notifications for ntfy must be allowed in your phone's settings.

From then on it checks on its own twice a day, at about 9 am and 5 pm Pacific
(an hour later during daylight saving time). GitHub can start scheduled runs
late, sometimes by hours, and sometimes skips one.

## What to expect

- **First run** only confirms each feed is being watched. It does not send the
  backlog of existing items.
- **New items** arrive one notification each, oldest first. Tapping one opens the post.
- **Busy checks** are rolled up. If a feed has more new items than its
  `max_individual` setting, you get a single notification listing the titles
  instead. Tapping it opens the feed's site.
- **Failures are visible.** If a feed cannot be read or a notification cannot be
  sent, the run goes red in the Actions tab with the reason, and anything that was
  not delivered is retried on the next run. Items already delivered are not sent again.

## Daily top 10 for re:Invent week

**Turned off** (`"enabled": false` in `feeds.json`). For re:Invent 2026 it ran
from Nov 29 to Dec 4. To use it again, set `"enabled": true` and update `start`
and `end`. While it is on, you get the day's 10 most important new announcements
once a day, with the 5 pm check:

- They arrive as 10 separate notifications, `#1` to `#10`. Tapping one opens that
  announcement. `#1` is sent last so it sits on top, and only `#1` makes a sound.
  Its text also says how many new items the 10 were picked from.
- **The usual one-by-one alerts pause during those days**, so the top 10 is the
  only thing you get. Items are still marked as seen, so nothing floods in
  afterwards. Regular alerts come back by themselves after the last list on
  Dec 5. To get both, set `"pause_regular_alerts": false`.
- On a day with nothing new, nothing is sent. Items that don't make the list are
  not carried over to the next day.
- To see what a list would look like right now: Actions tab > Check feeds > Run
  workflow > tick **Only show the daily top list...**. It ranks the last 7 days
  of items and shows the result on the run's summary page, without sending anything.

### How the 10 are picked

Each new item gets points from its title:

| Signal | Points |
| --- | --- |
| From a feed with `top_weight` (the AWS News Blog, which covers the headline launches) | +30 |
| A new launch ("Introducing", "Announcing", "New ...", "launches") | +12 |
| ...of something with a name ("announces API Portal", "Introducing Amazon Nova") | +4 more |
| Generally available | +14 |
| Preview / pricing news (including "at no additional cost") | +6 / +5 |
| Title mentions the list's label, such as a re:Invent recap | +15 |
| A `focus` term in the title (in the summary only: +1) | +6 |
| A minor change (console, dashboard, metrics, instance sizes, "ability to") | −6 |
| A Region expansion | −25 |
| A roundup post | −20 |

Ties go to the newer item. When the same launch shows up in both feeds (one
links to the other, or the titles match), it is picked once, and no more than 3
of the 10 can be about the same product. The `focus` list in `feeds.json` leans
the list toward AI and ML topics (Bedrock, Nova, AI agents, SageMaker,
Trainium...); edit it to change that. The preview lists every item it considered
with its points, which helps when tuning.

### Change the dates or settings

Edit `daily_top` in `feeds.json`:

| Field | Meaning |
| --- | --- |
| `label` | Name shown on the list, such as `re:Invent` |
| `start`, `end` | First and last day of the lists, like `2026-11-29` |
| `send_at` | The list goes out with the first check at or after this time, 24-hour, like `17:00` (default `18:00`) |
| `timezone` | Time zone for those dates and times, like `America/Los_Angeles` |
| `count` | How many items each list has, 1 to 20 (default 10) |
| `pause_regular_alerts` | Hold the usual one-by-one alerts during those days (default `true`) |
| `focus` | Words or phrases that earn extra points. A term starting with a capital letter must match exactly, so `Agent` matches "AWS DevOps Agent" but not Amazon Connect's "agents"; a term starting lowercase matches any case |
| `enabled` | Set to `false` to turn the list off without deleting it |

The AWS feeds only list their latest items: 20 for the News Blog, 100 for What's
New. On a very busy keynote day, some News Blog posts can scroll out before the
next check; their What's New announcements usually still make it in.

Next year, update the dates in `feeds.json`.

## Change what it watches

Edit `feeds.json`. Each feed takes:

| Field | Meaning |
| --- | --- |
| `url` | The RSS or Atom feed address (required) |
| `name` | Label shown in notifications |
| `site` | Page to open when a summary notification is tapped |
| `max_individual` | Most new items to send one by one in a single check. More than this arrive as one summary. `0` means always summarise. Default 10 |
| `top_weight` | Extra points for this feed's items in the daily top list. Default 0 |

A feed you add starts with its own "Now watching" confirmation on the next run.

To change the times, edit the `cron` line in `.github/workflows/check-feeds.yml`.
Times there are in UTC. Keep the daily top list's `send_at` at or before the
last check of the day.

## Optional settings

- `NTFY_TOKEN` (secret): an ntfy access token, if you use a protected topic.
- `NTFY_SERVER` (repository variable): your own ntfy server instead of `https://ntfy.sh`.

## How it works

`check_feeds.py` (Python standard library only) downloads each feed, compares the
item ids with `state/seen.json`, sends what is new, and updates that file. The
workflow commits `state/seen.json` back to the repo after each run, which is how
it remembers between runs. During the daily top list's dates, that file also
holds the items gathered for the next list.

Each run takes well under a minute. Public repos run Actions for free; a private
repo uses about 60 of your plan's included Actions minutes a month.

## Try it locally

```sh
python3 check_feeds.py --dry-run          # print what would be sent, change nothing
python3 check_feeds.py --test             # send one test notification
python3 check_feeds.py --preview-top 7    # the top list the last 7 days would make
python3 -m unittest discover -s tests -v  # run the tests
```
