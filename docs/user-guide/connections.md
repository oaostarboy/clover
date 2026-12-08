# Connections

Connect Clover to your email, calendar, files and work apps from the app (Settings → Connections) or by typing
`/connect` in any chat. `/connect` alone lists what you can connect and what already is. `/connect gmail` (or
`/connect you@yourshop.ca`) replies with one sign-in link. Only the owner can use it.

| Tool | How it signs in |
| --- | --- |
| Gmail, Google Calendar, Google Drive | Google's own sign-in page, then Allow |
| Outlook, Microsoft Calendar, OneDrive | Microsoft's own sign-in page, then Accept |
| Notion, Slack, Linear, Asana, Dropbox | The app's own sign-in page |
| iCloud, Zoho, Yahoo, other email | An app password. Clover fills in the mail servers from your address and opens the provider's app-password page |

## Where sign-ins are kept

Everything stays on the computer that runs Clover, in `<CLOVER_HOME>/connections/`, in files only you can read.
No Clover server sees a sign-in or your mail. When you sign in from the phone, the result goes to your computer
over the paired, encrypted link.

## When a sign-in runs out

Clover says so plainly ("Gmail needs you to sign in again"). Type `/connect gmail` or tap **Sign in again**.

## Client IDs (set up once by the Clover team)

Google and Microsoft sign-in need a Clover app registration. Until its client ID is set, the row says
"Not set up yet". Set it in `config.yaml`:

```yaml
connections:
  google:
    client_id: "...apps.googleusercontent.com"
  microsoft:
    client_id: "00000000-0000-0000-0000-000000000000"
```

(`CLOVER_GOOGLE_CLIENT_ID`, `CLOVER_GOOGLE_CLIENT_SECRET` and `CLOVER_MICROSOFT_CLIENT_ID` work too, for tests.)
Google's desktop client secret is not confidential by Google's own rules.
