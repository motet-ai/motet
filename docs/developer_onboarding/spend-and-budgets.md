# Spend and budgets

What agents cost is mostly what their model calls cost. Motet meters every call, shows you who spent what, and refuses calls past the limits you set. It is under **Manage › Cost**.

![The Spend page: today's cost, requests and tokens, whose keys paid, and cost by person](../images/manage-spend.png)

## What drives the cost

| Cost | What it is | Where you see it |
|---|---|---|
| **Model calls** | Tokens in and out of the model, priced per model. Usually most of the bill. Long conversations and agents that take many rounds cost more | **Spend**, **Model calls** |
| **Compute time** | How long your organization's seats ran, and at what size | **Compute time** |

A tool your team wrote costs nothing by itself; if it calls a model, that call is counted on the turn that used it.

## See what was spent

**Spend** shows today and this month, in UTC:

- **Who paid**: what ran on your organization's own provider keys, which your provider bills you for directly, and what ran on Motet's keys ([Model keys](./model-keys.md)).
- **Cost by person**: each person's spend today.
- **Tokens**: the breakdown behind the figure, with what caching saved.

**Model calls** lists the calls themselves. A conversation's cost is on the conversation.

```bash
motet cost summary                      # today; --date YYYY-MM-DD for another day
motet cost summary-by-principal         # each person's spend today
motet cost people --from 2026-12-01 --to 2026-12-31   # each person's spend over a range, 31 days at most
motet cost conversation conv-abc
motet cost seats --days 7
```

## Set limits

![The Budgets page: a daily and a monthly limit for the organization, and a daily and a monthly limit per person](../images/manage-budgets.png)

**Budgets** has four limits, each empty until you set it:

| Limit | Applies to | Resets |
|---|---|---|
| Daily limit | The whole organization's spend today | 00:00 UTC |
| Monthly limit | The whole organization's spend this month | The 1st, 00:00 UTC |
| Daily limit per person | Each person's own spend today, and each service-account token's | 00:00 UTC |
| Monthly limit per person | The same, for the month | The 1st, 00:00 UTC |

Limits are checked before a model call is made, so a call that would pass one is refused, not billed.

```bash
motet cost budget
motet cost budget-set --daily-limit 50 --monthly-limit 800
```

`budget-set` sets the organization's two limits and the alert threshold (`--alert-threshold 80`). The two per-person limits are set on the Budgets page.

## When a limit is reached

Model calls are refused until the day or month resets. The person sees why, in the chat: that they, or the organization, have reached the daily or monthly limit, when it resets, and that an admin can raise it.

The Budgets page shows a bar for each limit, coloured once spend passes the alert threshold (80% unless you change it).

## The limits

- **Nobody is sent a notice.** The alert threshold colours the bar on the Budgets page; it does not mail or message anyone. You find out by looking, or when someone is refused.
- **The per-person limit is one value for everyone.** You cannot give one person, one team or one service account a higher or lower one.
- **There is no budget for a project or an agent.** Spend is shown by person and by conversation, and capped for the organization and per person.
- **There is no export built for chargeback.** The figures are on these pages and behind `motet cost`, which prints JSON with `--json`.
- **Days and months are UTC**, for the figures and for when limits reset.
- **A limit that cannot be read does not stop a call.** When the store that holds the limits and the day's spend cannot be reached, the call goes ahead and the operator is alerted.
- **Only model calls are priced.** Compute time and the storage of kept workspaces are measured, in hours and GiB-days, with no dollar figure.
- **The record of each call is kept 400 days**, unless the operator sets another length. It is one setting for the service, not one for each organization.
