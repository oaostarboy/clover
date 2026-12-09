---
name: connect-accounts
description: "Use when connecting email, calendar or files. Fixes sign-in."
version: 1.0.0
author: Clover Cognition
license: MIT
platforms: [linux, macos, windows]
metadata:
  clover:
    tags: [Gmail, Outlook, Calendar, Drive, OneDrive, Connections, Sign-in]
---

# Connect accounts

Use when the user says things like "connect my email", "can you read my Outlook", "hook up my calendar", "what can you connect to".

## How sign-in starts
You have no tool that starts a sign-in. Sign-in always opens in the browser on the computer running Clover, and the user taps Allow. So give the steps. Keep them short and plain:

1. Type `/connect outlook` in this chat (use the right name from the list). Or open **Settings → Connections** and press **Connect** next to the app. On iPhone: Settings → Connections works too, and the sign-in opens on the computer.
2. The browser opens. Pick the account and tap **Allow**.
3. Go back to Clover. The row says **Connected**.

`/connect` alone lists what is available. `/connect name@gmail.com` also works and picks the right app from the address.

## Names that work
- `gmail` / `outlook`: read and send email
- `google-calendar` / `microsoft-calendar`: see and add events
- `google-drive` / `onedrive`: open and save files
- `icloud`, `zoho`: email with an app password (the Connections screen explains it)

If the user asks for something not in the list, say so and offer what is.

## After it connects
Check it works with one small read (latest email subject, next calendar event, first file in the drive) and say the result in one line. If it fails, go to the fixes below.

## Fixes
- Google "Verify it's you": choose **Try another way**, then **Tap Yes on your phone**.
- Microsoft "You've reached your limit with this sign-in method": choose **Use your password** or another method, or wait a while and try again.
- Windows SmartScreen warning when the app opens: **More info → Run anyway**.
- Browser did not open: copy the link Clover shows and open it in a browser on that computer.
- iPhone says "Can't reach your computer": make sure the computer is on and Clover is running, then retry.
- Work or school Microsoft account says it needs admin approval: their IT admin must approve "Clover". Say this plainly. A personal Outlook/Hotmail account works without it.
- Connect shows "Sign-in isn't set up in this build yet": the app needs updating (`clover update`, then restart Clover).

## Rules
- Never ask for a password in chat. Never paste or show tokens.
- Do not read mail or files until the user has connected and asked for it.
