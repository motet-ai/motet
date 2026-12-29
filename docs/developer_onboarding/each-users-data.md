# Each user's data

Every user of your app is a person in your organization. What they say, upload and connect is theirs. This page is what your app can show and remove for them with their own token, and what needs an admin.

## What a user can do from your app

Each of these is a call in `@motet/client`, made with the user's own token:

| Theirs | See | Remove |
|---|---|---|
| Conversations | `listConversations`, `getConversation` | `deleteConversation` |
| Files they uploaded and files their chats made | `listFiles`, `downloadFile` | `deleteFile`, `deleteChatFiles`, `deleteAllFiles` |
| What the agent remembers about them | `listFacts`, `searchConversations` | `forgetFact`; `setConversationExtraction` stops a chat being remembered at all |
| Accounts they connected | `listEntries` | Through the same lockbox calls |
| Schedules an agent set up for them | `mySchedules` | `suspendSchedule`, `deleteSchedule` |
| What your organization's admins can see of them | `getPrivacyNotice` | |

A user can correct a remembered fact (`updateFact`) or add one (`createFact`). Stored values of their connected accounts never reach your page.

## What one user costs

Motet records the cost of every model call against the person who caused it, and every turn carries its own cost.

- **An admin sees it.** Manage's **Cost › Spend** lists cost by person, and `motet cost summary-by-principal` prints it ([Spend and budgets](./spend-and-budgets.md)).
- **Your app, with a user's token, does not.** A user of your sign-in is refused every cost route.
- **Your backend reads it with a service account that can do nothing else.** An admin creates one with the scope `cost`, once:

```bash
motet service-account create --name portal-billing --scope cost
```

The token it prints reaches the cost reads and no other route. With it, your backend asks what each user of your sign-in cost over a range of UTC days, 31 at most a call:

```bash
curl -H "Authorization: Bearer $MOTET_COST_TOKEN" \
  "https://motet.example.com/api/v1/cost/people?from=2026-12-01&to=2026-12-31&provider=portal"
```

Each row is one person: `principal_id` (`idp:<your sign-in>:<the token's sub>`, the id your own token gave them; the answer carries no names), `cost_usd`, `requests`, `unpriced_requests` and `total_tokens`. `total_people`, `total_cost_usd`, `total_requests` and `total_tokens` cover everyone matched; `next_cursor` is the next page's `cursor`. `principal_id=` asks for one person. `getPeopleCost` in `@motet/client` makes the same call, and `motet cost people --provider portal --from 2026-12-01 --to 2026-12-31 --all` prints it. A user appears once they have made a model call in the range, a few seconds after the call. The figures are estimates from token counts, not a bill.

## Erasing a person

"Delete everything about me" is an admin's action, taken per project, with a reason:

```bash
motet privacy delete-person ada --reason "Account closed, ticket 91"
```

It removes the person's files, conversations, memories and connected accounts in that project, and cannot be undone ([Your people's data](./your-peoples-data.md#deleting-all-of-a-persons-data)).

To erase from your backend when a user closes their account, an admin creates a service account that can erase and do nothing else, in the project your sign-in uses:

```bash
motet service-account create --name portal-erasure --scope erase --roles tenant-admin --project support
```

The role is what the deletion requires; the scope limits the token to that one route, so it cannot read, chat, invite or change anything. Your backend then sends, for the user's id:

```bash
curl -X POST -H "Authorization: Bearer $MOTET_ERASE_TOKEN" -H "Content-Type: application/json" \
  -d '{"reason": "Account closed, ticket 91"}' \
  "https://motet.example.com/api/v1/privacy/people/idp:portal:user-8841/delete-all"
```

The answer counts what was deleted and what failed; send it again if anything failed. Each deletion is on the Audit record with its reason, under the service account's name.

## Seeing and stopping your users

An admin sees who has used your sign-in on Manage's **Organization › App sign-ins**: **People** on its row lists them, most recently seen first, by the name your token's name claim carries and their id (`idp:<your sign-in>:<the token's sub>`). Someone you have signed in who has not called Motet is not listed.

Each person has two controls there:

- **Sign out** refuses the tokens they hold now. They can sign in to your app again.
- **Disable** refuses them whatever token they hold, until an admin enables them. What they made stays.

**Disable** on the sign-in's own row refuses all of its people within seconds.

## The limits

- **Your users share one spending limit.** The daily and monthly limits on your sign-in cap what they spend together; one heavy user can stop the rest until the period ends.
- **A narrow service account does one job.** `cost` reads cost and `erase` deletes a person's data; what each reaches is fixed, and a person cannot hold either. An `erase` token deletes any person's data in its project, your staff's included, so keep it on your backend.
- **The cost read is per organization, not per sign-in.** A `cost` token reads what every person of the organization cost, not only your sign-in's users.
- **Every user of your sign-in has the same access.** You cannot give one of them a role.
- **Your users cannot sign in to Chat Explorer or Manage.** They reach Motet through your app.
