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

## Erasing a person

"Delete everything about me" is an admin's action, taken per project, with a reason:

```bash
motet privacy delete-person ada --reason "Account closed, ticket 91"
```

It removes the person's files, conversations, memories and connected accounts in that project, and cannot be undone ([Your people's data](./your-peoples-data.md#deleting-all-of-a-persons-data)).

## The limits

- **Your users share one spending limit.** The daily and monthly limits on your sign-in cap what they spend together; one heavy user can stop the rest until the period ends.
- **There is no credential that can erase and do nothing else.** Automating erasure from your backend means holding an admin's credential.
- **Every user of your sign-in has the same access.** You cannot give one of them a role.
- **Your users cannot sign in to Chat Explorer or Manage.** They reach Motet through your app.
