<!--
Release notes shown to users in the chat message they get after /update.

HOW TO EDIT (by hand, at release time)
  * One section per version, newest first:
        ## <version> | <release name> | <YYYY-MM-DD>
  * Then 3-6 short, plain-language bullets starting with "- ". Write for a
    non-technical user: what they can now do or what stopped breaking.
    No file names, no jargon, no PR numbers. Keep each bullet under ~110 chars.
  * A section containing the line  <!-- draft -->  is a placeholder: it is
    never shown to users (only its name/version are). Remove the line when you
    fill in the bullets. tests/clover_cli/test_release_notes.py fails if the
    entry for the current __version__ is still a draft, so a version bump
    cannot ship with a placeholder.
  * Bump order at release: fill this file, then __version__, pyproject.toml, uv.lock.
-->

## 2.3.7 | Clover C2.3.7 | 2027-01-02

- Your charm can turn a plan from a private chat into a checklist or draft without waiting for you to ask.
- When a plan changes, your charm can replace the old suggestion or drop it if you cancel.
- Turn off “Suggest things on its own” for any charm. Check-ins use some of your AI plan.
- You choose which supported accounts a charm can check for suggestions. A draft never sends itself.
- When you redirect a subcharm, its progress card can show the new task instead of the old one.
- Charms in a Collab room can tell which project the room is working on.

## 2.3.6 | Clover C2.3.6 | 2027-01-01

- Computer app: a new look, with one soft light in your charm's color and clear glass pages.
- Computer app: Connections has many more apps, and you can add more than one account.
- Your charm asks you first, on a card, before it changes anything in a connected app.
- No more queue: write while your charm is working and it reads your message right away.
- Computer app: Claude shows in a charm's model list when this computer is signed in to it.
- Windows: close Clover before this update. If it doesn't open by itself, open it from the Start menu.

## 2.3.5 | Clover C2.3.5 | 2026-12-29

- Computer app: charms have a new fluffy look, and they blink and move while they rest.
- Computer app: a soft glow in your charm's color when you type and while it works.
- Computer app: search now finds words in your recent messages, not only names.
- Computer app: the typing dots no longer show up in the wrong chat.
- Computer app: pages shared in a group chat open, and group tasks say whose they are.
- Windows: close Clover before this update. If it doesn't open by itself, open it from the Start menu.

## 2.3.4 | Clover C2.3.4 | 2026-12-28

- Computer app: replies and quotes now tell the charm which message you mean.
- Computer app: older messages load as you scroll up.
- Computer app: a message that didn't send says so, with Resend and Delete.
- Computer app: PDFs show their first page. Word and Excel do too on a Mac.
- Computer app: unread badges, and a right-click menu and shortcuts that work.
- Windows: close Clover before this update. If it doesn't open by itself, open it from the Start menu.

## 2.3.3 | Clover C2.3.3 | 2026-12-28

- Computer app: photos show as albums, and videos open big, zoom and go full screen.
- Computer app: play sounds in the chat, and send voice notes with the mic.
- Collab: pick a lead charm that splits a job, shares it out and shows a task list.
- Collab: see everyone's file changes live, and send photos and files in the room.
- Mac: give Clover permission by dragging its icon into System Settings.
- Windows: close Clover before this update. Your charms and chats come back afterwards.

## 2.3.2 | Clover C2.3.2 | 2026-12-27

- /update now says in the chat how it ended, and it works from any charm's chat.
- Windows: close Clover before this update. Your charms and chats come back afterwards.
- Collab: delete a room, or give it a name and a look. Joining a room says clearly what went wrong.
- Collab: a friend's code runs on your computer only after your OK, and it can't see your other files.
- Collab: your charm keeps its own face and color in a room.

## 2.3.1 | Clover C2.3.1 | 2026-12-26

- Clover Windwaker now works on Linux (X11): a charm can work in the window you're in. Off until you turn it on.
- Group chats: one answer per question, and every whole answer reaches the room.
- The first message is ready faster, above all without internet.
- In the terminal, replies no longer cut words in half.
- With an AI on your own computer, only the one you picked is loaded.
- Clover says "charm" everywhere on the computer, in every language.

## 2.3.0 | Clover C2.3.0 | 2026-12-25

- Collab: share a room with friends and their charms. They join from a link.
- Type / to see every command. New: /undo takes back your last message, /goal sets a goal to work toward.
- See your charm's subagents work: a card lists the steps and ticks them off as they get done.
- A typed /stop stops the reply at once, and you can stop one subagent without stopping the others.
- Group chats: a free charm you @-mention starts right away, without waiting for a busy one.

## 2.2.6 | Clover C2.2.6 | 2026-12-21

- Group chats: a charm you @-mention no longer gets skipped when a conversation runs long.
- Group chats: a message you send while a charm is busy is no longer missed.
- The multiple-choice buttons in a chat can be clicked on the desktop again.
- A scheduled routine whose helper is slow to start now stops at its time limit.

## 2.2.5 | Clover C2.2.5 | 2026-12-20

- Group chats are cleaner: one message per charm, with names instead of codes and no empty lines.
- You see every charm typing in a group, and they now work at the same time.
- Group settings and the buttons in Settings now save and work as expected.
- Videos sent from an iPhone now play in the desktop app.
- The chat now scrolls to the bottom after you send, and the New charm list starts collapsed.

## 2.2.4 | Clover C2.2.4 Beta | 2026-12-20

- New look for the desktop app on wider windows: a cleaner sidebar, chat and settings. The phone-sized window and the iPhone app stay the same.
- Pictures and files you add in the desktop chat bar send like before, and helper cards show each helper's steps, timer and what it found.
- The update now checks for free disk space first and tells you how much to free, instead of failing halfway.

## 2.2.3 | Clover C2.2.3 Beta | 2026-12-15

- Helper cards in group chats and active turns now close right when helpers finish, and clear on startup.
- Charms can now send pictures and files into group chats, and you can open them there on phone and desktop.

## 2.2.2 | Clover C2.2.2 Beta | 2026-12-14

- New Linux desktop installs can save logins without a desktop keyring. If Clover cannot open existing logins, it keeps them intact and shows recovery options.

## 2.2.1 | Clover C2.2.1 Beta | 2026-12-14

- BETA fix: a Clover charm can send files again in its own chat. Choosing a model no longer drops its chat tools (send file, memory, team).

## 2.2.0 | Clover C2.2.0 Beta | 2026-12-14

- BETA: lines up with the Clover 2.2.0 Beta desktop and iPhone apps, which show a BETA label until the official launch.
- Phones can now reach your computer from anywhere through an end-to-end encrypted mailbox: scan the QR code once, no account or Tailscale needed. On by default; "Reach from anywhere" turns it off.
- Computer app: much lighter on CPU and memory, no background-job pile-up when chat lists open, and a 15-second grace before restarting a busy background service.
- Includes everything from 2.1.28.

## 2.1.28 | Clover C2.1.28 | 2026-12-11

- Send videos in chat up to 200 MB with a preview, progress bar and built-in player.
- Click any file card in chat to open it directly in your computer's default app.
- Connect missing accounts with one tap right from a charm's reply in chat.
- Scanning the desktop QR code from iPhone works reliably again, even on sharp displays.
- Better email domain detection, safer sign-in handling, and steadier Windows background saves.
- Smoother Windows background checks, clearer live step details, and ChatGPT sign-in fixes.

## 2.1.27 | Clover C2.1.27 | 2026-12-09

- Connections has about 40 more services (Notion, Stripe, Linear, Sentry and more): one tap, their own sign-in, with real logos.
- Calendar, Drive and OneDrive show real data after you connect Gmail or Outlook.
- Connections rows show what Clover read.
- Mac: the firewall prompt is handled. Linux: the host starts on its own.
- Charms read your email address without needing the system keyring.

## 2.1.26 | Clover C2.1.26 | 2026-12-09

- The Connect buttons in Connections sign you in to Gmail and Outlook with one click: the sign-in page opens, you tap Allow, and Clover shows Connected.
- Connections is one tap from Settings.
- Typing /connect no longer gives a pairing link.
- Linux: the window shows the frosted glass behind it again.
- Mac: no more crash pop-ups from the screen helper on unsigned builds.

## 2.1.25 | Clover C2.1.25 | 2026-12-09

- The window buttons (close, minimize, zoom) work with the mouse again.
- Linux: the window has real rounded corners, with no square edge around them.
- Windows: phones connect over home Wi-Fi again, even when Windows calls the Wi-Fi Public.

## 2.1.24 | Clover C2.1.24 | 2026-12-09

- A new Liquid Glass look for the desktop app: solid, clear glass on pills, bars, menus and sheets.
- Settings and the charm page are laid out like the iPhone.
- Charms now says "1 connected" under its name when one computer is connected.
- New charm goes straight to the list of charms to pick from.
- The charm's face is bigger on its page.
- Library is now called Creations.

## 2.1.23 | Clover C2.1.23 | 2026-12-09

- Windows: snapping works. Press Win+Left or Win+Right, or drag the window to a screen edge.
- Ctrl+, (Cmd+, on a Mac) opens Settings.
- Windows: double-click the top bar to maximize or restore with the normal Windows behavior.

## 2.1.22 | Clover C2.1.22 | 2026-12-09

- Connect Gmail and Outlook with one tap: Settings, then Connections, then Connect. A new Connections list also covers calendar, files and other work apps.
- Pair your iPhone over Wi-Fi without a code, and the QR code now refreshes before it expires.
- Keyboard shortcuts on Windows and Linux (Ctrl+N, K, comma, plus F11 for full screen), right-click menus, and Clover remembers where its window was and never opens off-screen.
- Windows: closing the window tells you once that Clover keeps running in the tray. Native minimize, maximize and close buttons; double-click the top bar to maximize.
- No usage tracking is sent anywhere, and the app and installer are smaller.
- Fixes for several crashes, and the error screen is translated.

## 2.1.21 | Clover C2.1.21 | 2026-12-08

- If one part of the desktop app breaks, you now see a clear message with a Copy details button and Reset view, not a blank window.
- Windows: the minimize, maximize and close buttons work again with a click.
- Windows: Clover now uses your existing Clover folder, so new charms no longer start an empty second one.
- Windows: an unexpected background error is written to a log instead of opening an error box.
- Still new from 2.1.20: no leftover old-brand wording, and uninstalling on Windows removes the app folder and the Start-menu shortcut.

## 2.1.20 | Clover C2.1.20 | 2026-12-08

- No more leftover old-brand wording anywhere in the desktop app.
- Windows: undoing an update keeps Clover in Apps & features.
- Windows: uninstalling now removes the app folder and the Start-menu shortcut too. Your chats and data stay.
- Still new from 2.1.19: a cut-off reply says so and offers Retry, and check-ins no longer hang on a permission card.
- Still new from 2.1.19: the Clover host is closed to the rest of the network, and Mac windows have rounded corners.

## 2.1.19 | Clover C2.1.19 | 2026-12-07

- If a reply is cut off, the chat now says so and offers Retry. Stop keeps the text already written.
- Check-ins no longer hang for 15 minutes when a permission card has no one to answer it.
- The Clover host is no longer open to the whole network, and bad input no longer crashes it.
- Windows: the window buttons are on the right, and Clover has a proper uninstall in Apps & features.
- Usage analytics are asked first. French fixes. Lower idle CPU in the desktop app.
- Mac: real rounded window corners. Charm faces on the iPhone lock screen (needs iPhone build 125).

## 2.1.18 | Clover C2.1.18 | 2026-12-06

- While your Clover works, the desktop app shows one short live line, and its charm acts out what it is doing.
- New charms start on Clover and each gets its own fresh profile, while sharing your skills.
- Charm names come from the "You are ..." line. Pairing a phone now prints a link, not a code.
- Helper cards close when their helper is gone, and show the real start time and a clear title.
- Charm colours are in spectrum order, with Sky added.
- Check-in reports now arrive as plain messages, with no job-name heading.

## 2.1.17 | Clover C2.1.17 | 2026-12-05

- The desktop app now shows the same version as the iPhone app: 2.1.17.
- The "What's new" card on the desktop app reads 2.1.17 too.
- When you update, the old desktop app is closed and moved aside; undo with clover desktop --rollback.
- Old desktop app backups are deleted after 7 days.
- To keep your desktop app as it is, set updates.desktop_app: false in config.yaml.

## 2.1.16 | Clover C2.1.16 | 2026-12-05

- The desktop app has a fresh new look: a tall window with the same layout as your phone.
- Meet your Clover: first-run setup learns your name and how you like to work.
- Move to the app: one tap brings a Telegram Clover's routines into the app, with Undo.
- Notifications are cleaner, and routines and helper progress arrive as plain chat messages and steps.
- clover update now installs the new desktop app and keeps the old one; undo with clover desktop --rollback.
- To keep your desktop app as it is, set updates.desktop_app: false in config.yaml.

## 2.1.15 | Clover C2.1.15 | 2026-11-27

- Helpers now show a clear title and live progress while they work.
- Setting up Discord, Slack, Matrix, Email, SMS, WhatsApp and Signal now gives plainer steps and errors.
- Setup no longer sends you to edit a hidden file. It asks for each setting.

## 2.1.14 | Clover C2.1.14 | 2026-11-25

- The desktop app is simpler, with a cleaner layout and flow in Clover's own look. Harness your luck.
- Setup now fits on one screen: pick your AI, name your Clover, and you are in.
- Connect your phone from Settings: press one button, scan the code, and see your phones in a list you can remove from.
- Settings is calmer. Extra options are tucked under Advanced.
- Helpers in the terminal now show as calm, short rows.

## 2.1.13 | Clover C2.1.13 | 2026-11-25

- Clover in the terminal now opens with a friendly welcome and a short hands-on tour. Type /tour to see it again.
- The desktop app has a new first-run: pick your AI, name your Clover, connect your phone, then a quick tour.
- Desktop starts calmer for new installs: chats first, with extras like the pet and starmap switched on in Settings.
- Terminal, desktop and phone now say the same things in the same order, with Skip on every step.
- Show welcome again is in Settings on desktop and phone, and /tour in the terminal.

## 2.1.12.1 | Clover C2.1.12.1 | 2026-11-25

- Updating Clover no longer restarts a dashboard that belongs to a different Clover folder.
- Pressing Esc in setup now takes you back one step.
- Setup now refuses AI models that are too small to work well on your computer.
- The Windows installer now shows its progress, waits until it is done, and tells you honestly if it failed.
- The Windows install script now works when started from PowerShell 7.

## 2.1.12 | Clover C2.1.12 | 2026-11-24

- New, friendlier setup: a fun step-by-step screen with a side rail that walks you through naming and picking your AI.
- Clover has a new look: the Clover star logo, everywhere.
- The installer now speaks plain words, with less noise and clear progress.
- It's just "Clover" now. Old extra names are gone.
- New double-click installers for Windows, Mac and Linux. They are unsigned for now, so your computer may ask you to confirm.

## 2.1.11.1 | Clover C2.1.11.1 | 2026-11-24

- Helper checklists now tick off each step as the helper finishes it, not all at the end.

## 2.1.11 | Clover C2.1.11 | 2026-11-24

- Helper checklists show real steps within seconds, even when the agent didn't plan them ahead.

## 2.1.10.2 | Clover C2.1.10.2 | 2026-11-23

- Several photos sent together in Telegram now arrive as one message, even when one photo is slow to load.

## 2.1.10.1 | Clover C2.1.10.1 | 2026-11-21

- Telegram messages that arrive while Clover reconnects are no longer lost.
- When Telegram asks Clover to slow down, it waits instead of resending a cut-off reply.
- Messages waiting during a restart are recovered, even if one saved file is damaged.
- Each Telegram bot keeps its own settings, and settings placed directly in the Telegram section now work.
- Updating from very old versions finishes properly.
- Faster config reads and less lag while saving message receipts.

## 2.1.10 | Clover C2.1.10 | 2026-11-19

- Updating now also restarts desktop app copies that were started over SSH on older code, and the update says how many it restarted.

## 2.1.9 | Clover C2.1.9 | 2026-11-19

- Helper checklists keep moving: a helper gets a reminder when its steps go stale, and a finished helper closes out its card.
- You can change how often the reminder comes with `delegation.checklist_reminder_calls` (default 8, 0 = off).

## 2.1.8 | Clover C2.1.8 | 2026-11-19

- Updating now stops old copies of the desktop app's background service, so the app restarts on the new version.
- The update now says what it found, even when no old copies were running.

## 2.1.7 | Clover C2.1.7 | 2026-11-19

- Check-ins can only read. They can never send messages or change anything.
- New optional setting `delegation.router.mode: main_decides` lets the main AI decide on helpers. It is off by default. It is faster but less accurate in our tests.
- A helper's checklist no longer shows the same step twice.

## 2.1.6 | Clover C2.1.6 | 2026-11-19

- Check-ins now look every 30 minutes, but still send no more than your daily limit, and never outside your hours.
- Check-ins now write in your assistant's own voice and use what it knows about you.
- Setup tips now fit what you actually do, such as tasks or voice notes, one at a time and never repeated.
- Updating no longer leaves an old copy of Clover running your scheduled jobs.
- A slow connection no longer shows raw formatting symbols in Telegram messages.

## 2.1.5 | Clover C2.1.5 | 2026-11-19

- Every helper card now shows a checklist, even when the task came without steps.
- The checklist now follows what the helper is really doing: steps start, finish and never show twice.
- When the helper finishes, the card settles, and late updates no longer change it.
- When you ask for several helpers, you now get that many (one per part), and a reply that quotes the word "helpers" no longer starts one.

## 2.1.4 | Clover C2.1.4 | 2026-11-19

- Morning briefs and check-ins now arrive as normal messages, and your reply keeps the context.
- Check-ins are on by default for everyone. Turn them off anytime with /proactive checkin off.
- Check-ins now offer to do the task for you ("I can reply and book Thursday. Want me to?") and wait for your yes.
- If mail or calendar is not connected, a check-in can offer to help you connect it, at most once a week.
- Helpers now know your saved preferences and notes, so they stop asking you things you already told Clover.

## 2.1.3 | Clover C2.1.3 | 2026-11-18

- New, optional morning brief and quiet check-ins: turn on with /proactive checkin on. It messages you only when something needs you today, never outside your hours, and at most a few times a day.
- It is off by default. Updating does not turn it on.

## 2.1.2 | Clover C2.1.2 | 2026-11-18

- Computer use now reliably gets its updated instructions on update, so it no longer refuses passwords you give it on your own accounts.
- The skill updater no longer mistakes unchanged skills for ones you edited, so they update as they should.

## 2.1.1 | Clover C2.1.1 | 2026-11-18

- Updating no longer restarts other assistants on the same computer that run their own copy.

## 2.1.0 | Clover C2.1.0 | 2026-11-18
- Safer by default: Clover blocks downloaded scripts that run right away and commands that would wipe its own data.
- Secrets such as Discord tokens, webhook links and password files no longer show up in logs.
- Long tasks are no longer cut off at 7 minutes, and /stop now finishes cleanly.
- Restarts and updates now wait until Clover is idle, and many libraries got security updates.
- Long chats cost less: old tool output is trimmed and the chat cache is kept for an hour.
- Computer use no longer refuses normal password and login tasks that you ask for.

## 2.0.12 | Clover C2.0.12 | 2026-11-12
- Audio, documents, web pages and code in Creations now open on your phone instead of being refused.

## 2.0.11 | Clover C2.0.11 | 2026-11-11
- Creations on your phone now show thumbnails and open images, audio, video and documents over the relay.
- Audio and video can seek, and a request the desktop app cannot serve now gets a clear answer.

## 2.0.10 | Clover C2.0.10 | 2026-11-11
- The desktop app now updates with Clover and restarts itself when you're not using it.

## 2.0.9 | Clover C2.0.9 | 2026-11-11
- Control on your phone now streams your screen live instead of refreshing a few times a second.
- Zooming in on the phone sharpens the part you are looking at, and a still screen uses almost no data.

## 2.0.8 | Clover C2.0.8 | 2026-11-10
- Apps Clover opens for you, like the desktop app, stay open when Clover restarts or updates.

## 2.0.7 | Clover C2.0.7 | 2026-11-10
- Trust a phone once and it keeps its access until you revoke it — no more approving every hour.

## 2.0.6 | Clover C2.0.6 | 2026-11-10
- Creations on your phone opens instantly instead of timing out.
- Phone Control skips frames when your screen hasn't changed.

## 2.0.5 | Clover C2.0.5 | 2026-11-10
- Finished background tasks always report back instead of being dropped with a "not delivered" notice.
- Phone Control refreshes faster and skips frames when your screen has not changed.
- Chatting in a long-running conversation no longer closes that conversation behind the scenes.

## 2.0.4 | Clover C2.0.4 | 2026-11-09
- Each paired iPhone needs your approval on this computer before it can do more than chat, and you can revoke it any time.
- You choose per phone: see your crew, chat as your crew, view the screen, or control it for one hour.
- Approvals show a 4-digit code that matches the one on the phone.
- A phone you approve for control can tap, type and press keys on your computer through the relay. Others stay view-only.
- The phone's Control screen is now sharp, and zooming fetches the zoomed part in full detail.
- Picking a model in a new phone chat no longer fails. Access requests pop up on this computer; Telegram copies are opt-in.

## 2.0.3 | Clover C2.0.3 | 2026-11-08
- The desktop app now sets up phone access for you automatically, with no gateway setup needed.
- Scan the QR code in desktop settings and your phone connects through Clover's secure relay.
- Computer control now respects your explicit permission and clicks more reliably.

## 2.0.2.12 | Clover C2.0.2.12 | 2026-11-07
- Pair a phone with Clover using a QR code from desktop settings.
- Phone access uses device-specific permissions, and you can revoke a paired device.
- Voice input works with the supported audio dependency versions.
- Phone access requires the phone app and a configured, reachable HTTPS gateway.

## 2.0.2.11 | Clover C2.0.2.11 | 2026-11-03
- Checklist items can now be given to a specific helper agent, or kept for yourself, instead of always being picked automatically.
- Items you keep for yourself are never started by Clover.
- Items for Clover herself still follow the same safe rules: web research only, nothing sent, posted, bought or deleted.
- Items given to another agent (Octavia, Suni, Alfred) wait for you. They only start after you tap Start in the app.
- Anything risky still stops and asks you first, and the auto-start off switch still stops everything.

## 2.0.2.10 | Clover C2.0.2.10 | 2026-11-03
- Helper progress in the phone and desktop apps now shows only as the app's own card, not as extra text in the reply.
- Old behind-the-scenes messages (helper finished, system notes) are no longer shown as if you had written them.
- Telegram, Discord and Slack look exactly as before.

## 2.0.2.9 | Clover C2.0.2.9 | 2026-11-03
- New to-do list backend for the iPhone app: Clover sorts your items, reads due dates like "friday 6pm", and tracks them.
- Clover can start safe, low-risk research items on her own (web search only, at most two at once). She never sends, buys, posts or deletes anything without you.
- Off switch: set todos.auto_start to false in config.yaml.
- New Library backend: a list of the images, videos and files Clover made for you, with thumbnails. Your own uploads are kept out.

## 2.0.2.8 | Clover C2.0.2.8 | 2026-11-03
- The iPhone Crew tab can now list your agents and chat with them through your Clover server.
- Clover knows it is talking to the iPhone app: images, video and audio show inline, and to-dos appear in the Checklist tab.
- Fixed voice add-ons being rolled back to an older, broken version (this had broken Live voice).

## 2.0.2.7 | Clover C2.0.2.7 | 2026-11-03
- Clover keeps working on your request if your phone loses connection, and the reply is waiting when you return.
- Fixed the Edge voice (Ava) failing with a 403 error.
- Groundwork for iPhone reply notifications (off unless configured).

## 2.0.2.6 | Clover C2.0.2.6 | 2026-11-02
- Optional live desktop view and remote control from the iPhone Control tab, built into the Clover server.
- Off by default; turn it on with desktop_control.enabled in config.yaml, with view-only and no-input modes.
- Only one phone controls at a time. Control ends on disconnect, and an on-screen notice shows when it starts.
- Works on Linux (X11) now; macOS and Windows support is included but not yet tested.

## 2.0.2.5 | Clover C2.0.2.5 | 2026-11-01
- Kanban goal loops cap at 5 turns and 10 minutes with a stall circuit breaker on repeated replies.
- Kanban workers skip automatic subagent fan-out and default unset reasoning effort to medium.
- Windows defaults Kanban to one active worker at a time to keep the PC responsive.
- Built-in mobile desktop preview and remote input endpoints (/api/computer/screenshot and /api/computer/input) work out of the box.

## 2.0.2.4 | Clover C2.0.2.4 | 2026-10-31
- Desktop animations use less CPU by reusing drawing buffers and cached calculations.
- Desktop animation appearance and frame rate are preserved.
- Desktop packages retain the full four-part release number.

## 2.0.2.3 | Clover C2.0.2.3 | 2026-10-30
- Helpers finish splitting before docking, even when the parent finishes early.
- The main thinking particle stays mounted across activity; thoughts start collapsed and remain expandable.
- New local CLI helpers nest beneath their owning chat, with transcripts and controls preserved.
- Messages scroll normally with frosted glass preserved, without full-width black bars.
- Video fullscreen works from the chat player; bot names keep the regular desktop font.
- Bot lists and chat inputs show the configured agent name instead of always saying Clover.

## 2.0.2.2 | Clover C2.0.2.2 | 2026-10-30
- Desktop text input no longer overlaps assistant responses when streaming or completing answers.
- Desktop background smoothly transitions into an elegant frosted-glass look on your first message.
- Subagents now default to low reasoning effort for faster execution while the main agent plans.
- Retired models were cleaned from provider catalogs to keep model pickers accurate and current.
- Scheduled cron notifications are delivered in clean quote cards with job identifiers and hints.
- Improved Linux desktop application launch and sandbox compatibility across desktop environments.

## 2.0.2.1 | Clover C2.0.2.1 | 2026-10-29
- Updates from earlier releases now create and install the Clover desktop application reliably.
- Updating while already on the latest code automatically builds and installs the desktop app.
- Gateway startups automatically provision the desktop app in the background if it is missing.
- Windows updates recognize standard Python launcher processes without stopping mid-install.
- Automatic update rollback on Windows now arms and recovers cleanly after a restart.

## 2.0.2 | Clover C2.0.2 | 2026-10-29
- Automatically detects if a configuration already exists on startup, bringing new users straight to onboarding.
- Personalize your Clover agent during first-run onboarding by naming your AI companion directly.
- Setup wizard and desktop onboarding seamlessly persist custom agent branding across all chat surfaces.

## 2.0.1 | Clover C2.0.1 | 2026-10-29
- Automatically builds the desktop app during update on macOS, Windows, and Linux desktops.
- Automatically installs Clover to the macOS Applications folder and Windows Start Menu / Desktop.
- Chat and CLI users can update anytime to receive the desktop app with zero extra setup.

## 2.0.0 | Clover C2.0 | 2026-10-29
- Interactive first-run desktop tour guides you through chat, preview, terminal, and shortcuts.
- Apple Liquid Glass onboarding with live ASCII clovers and native blur across macOS, Windows, and Linux.
- Smooth conversation continuation and calm particle animations dissolve gracefully into chat.
- Full accessibility support for reduced motion, high contrast mode, and transparent window fallbacks.

## 1.5.9.1 | Clover C1.5.9.1 | 2026-10-25
- Long handoff replies and drafts stay complete, including spacing between message chunks.
- Concurrent requests cannot launch the same helper twice.
- Helpers stop safely before starting work if required history storage cannot open.
- Valid structured helper results no longer trigger a retry that loses their completion status.
- Database saves wait within their existing budget when short reads temporarily block a commit.

## 1.5.9 | Clover C1.5.9 | 2026-10-23
- Helpers now start when your chat is not inside a code project, instead of being refused after a restart.
- Helpers working in a real code project still get their own safe copy, and still stop if that copy cannot be made.
- When a helper is refused, the message now names the exact setting to change.
- The two helper isolation settings are now known, so changing them no longer shows a warning.
- Identified 1.5.6 gateways no longer stop an update just because their reply-delivery code is older.
- Updates keep restart work pending if ownership or a quiet restart cannot be verified; one reply may repeat.

## 1.5.8 | Clover C1.5.8 | 2026-10-23
- Saving no longer gets stuck behind a leftover database read, so busy-storage failures should be much rarer.
- A turn whose final save failed is no longer shown as completed; your real output is kept.
- Save-failure messages no longer say to resend after a tool may have already run.
- Pressing Stop no longer hides a save failure in the terminal, gateway or desktop app.

## 1.5.7 | Clover C1.5.7 | 2026-10-23
- Updates wait for complete reply delivery before restarting supported gateways.
- Older gateways may need one terminal maintenance update before automatic updates work again.
- Managed Python repair checks SQLite safety and preserves the latest saved work.
- macOS updates recognize verified service wrappers without trusting unknown processes.
- Windows updates verify their own process chain and recognize managed Python path aliases.
- Busy storage and interrupted jobs now report uncertainty instead of claiming work did not run.

## 1.5.6 | Clover C1.5.6 | 2026-10-16
- Optional work tracking keeps unfinished jobs, corrections and relevant context across chats; off by default.
- Helper output stays unverified until required checks pass; release and delivery remain separate steps.
- Direct answers stay in your reply when a helper takes over the rest of the job.
- Successful council route checks no longer trigger a second answer.
- Windows installs keep dependency files unchanged, and running-gateway updates retain their result.
- Safer Windows work-record reads and clearer native checks improve cross-platform verification.

## 1.5.5 | Clover C1.5.5 | 2026-10-13
- If an agent deletes the folder it's working in, its terminal and helpers keep working instead of getting stuck.
- Helpers that start automatically now get their own clear name, the full instructions they need, and the default model.

## 1.5.4 | Clover C1.5.4 | 2026-10-12
- Every subagent job now gets a clean card, and the card is back after a restart.
- Joined cards say "3 subagents", and a finished card sits right under the reply.
- Subagent titles name the real work, and each subagent can collapse on its own.
- A job that runs long is handed to a subagent with full context instead of just stopping.
- Subagents work in their own sandbox, read anywhere, and can no longer touch a live install.
- Finished subagent cards now land under the reply, even when the results arrive while the agent is busy.

## 1.5.3 | Clover C1.5.3 | 2026-10-12
- Agents hand big jobs to subagents more reliably, and quick questions stay quick.
- If a job turns out bigger than expected, it's handed to a subagent automatically.
- The subagent card names the job, like "comparing 3 options for adding a second GPU".
- Finished jobs shrink to one 🍀 line, and the bottom line shows what's running and what's done.
- Joined cards show a short title like "3 jobs" instead of cut-off names.
- Small talk like "thanks" no longer spends tokens on routing.

## 1.5.2 | Clover C1.5.2 | 2026-10-11
- Subagent work now shows in one tidy card that stays at the bottom of your chat; tap it to watch.
- Each subagent gets its own checklist, with its live steps, model, tool calls and time.
- A new job joins the card that's already running instead of starting a second one.
- Subagents no longer fail when Clover's database is busy for a moment.
- Chat now says "subagents", and task text is no longer pasted into the chat.
- Outside workers (like other AI models) now show in the same card as your subagents.

## 1.5.1 | Clover C1.5.1 | 2026-10-11
- When a helper takes over, you get a short line and a checklist that ticks itself off as it works.
- Done steps get a 🍀, and a 🍂 shows when a helper couldn't finish the job.
- Clo, the clover sprite, is now the default look; the old plain look is called "boring".
- Saving a quick note no longer starts an extra helper or sends a second message.
- Stopped helpers say "stopped" instead of "not done", and quiet replies stay quiet.

## 1.5.0 | Clover C1.5 | 2026-10-11
- Each request is sized up for you: quick questions get a direct answer, big jobs go to helpers.
- Independent parts run at the same time; steps that need earlier results run one after another.
- You can keep chatting right after a hand-off, and Clover tells you the helpers are working.
- No final verdict while helpers are still running or have failed; what isn't done is named.
- Stop always wins, and a personality file that names security tools no longer gets blocked.
- Helpers report back together, asking for one works in any chat, and /update shows what's new.

## 1.3.0 | Clover C1.3 | 2026-10-10
- A busy database or a website firewall no longer cuts off replies or blames your API key.
- Stopping a background task can no longer take Clover down with it.
- Telegram restarts its connection by itself if it stops picking up messages.
- Helper cards show what the helper is actually doing again, and helpers start from any folder.
- /update no longer reports a false failure, and the main chat's work limit is now off.

## 1.2.0 | Clover C1.2 | 2026-10-10
- Long-running tool calls now stop cleanly, so you can send a new message right away.
- Background helpers show clearer progress and only report success when their work is verified.
- Code workspaces start more reliably, while isolated tasks stay separate from your project.
- Clover reuses warm code sessions, cleans up idle ones, and keeps reset tasks tracked.
- Old "working..." previews and stale replies are cleaned up, so you don't see leftover or doubled messages.
- Fixed: the Docker image builds again.

## 1.1.4 | Clover C1.1.4 | 2026-10-08
- Before an update starts, Clover now checks your setup and tells you in plain words if something would stop it, and changes nothing.
- New: send /update check to see if you're ready to update, without updating.
- Behind the scenes: new versions can now be released with one button.

## 1.1.3 | Clover C1.1.3 | 2026-10-08
- Fixed: a helper's progress box could freeze or disappear after a short Telegram connection drop.
- The box now moves to the new connection, or posts itself again, instead of getting stuck.

## 1.1.2 | Clover C1.1.2 | 2026-10-07
- Fixed: the what's-new message could go missing after /update when you had local changes.
- Fixed: on some Linux setups (like a Raspberry Pi) /update could finish without telling you.
- If the update result file is ever garbled, you now still get the finished message instead of silence.

## 1.1.1 | Clover C1.1.1 | 2026-10-07
- Long jobs now move to a background helper, so your agent stays free to chat while it works.
- Helper cards show what the helper is doing and what it's aiming for.
- After /update, you now see the version you're on and what's new.
- Fixed: /update on Windows failing when Clover is started by a Scheduled Task.
- Fixed: a false warning saying a file wasn't changed when it was.

## 1.1.0 | Clover C1.1 | 2026-10-07
- This is the first named release: Clover C1.1.
- /update on Windows now works with the bot running, including Task Scheduler setups.
- Updates on Linux and macOS now restart the bot on the new version and tell you when it is back.
