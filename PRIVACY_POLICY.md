# Privacy Policy

**Last Updated:** December 20, 2026

This Privacy Policy explains what information this Discord application (**"the Bot"**) collects, how it is used and stored, and how you can request deletion of your data.

## 1. Data We Collect and Store
The Bot uses isolated per-server SQLite databases (`data/guild_<server_id>.db`) and stores only the data necessary to operate its features:

* **Server Configuration & Security:** Server ID, prefix, channel/role IDs (logs, quarantine, verification, TripWire, welcome, review queues), extra owners, whitelist entries, Automod rules/word lists, saved role IDs for quarantined/stripped users, Buster Call role permission backups, and server structure snapshots (role, category, and channel metadata/overwrites).
* **Moderation & Verification:** User IDs, moderator IDs, warning reasons, timestamps, and aggregate verification success/failure counts.
* **Tickets & Transcripts:** Ticket IDs, panel settings, opener and staff user IDs, priority, status, close reasons, form answers, star ratings, and on-demand HTML message transcripts (up to 500 messages per ticket, generated only when closing or requested by staff and sent directly to the configured log channel and/or ticket opener via DM rather than stored permanently on the server).
* **Applications:** Applicant user IDs, submitted form answers, reviewer vote selections (user ID and up/down vote), status, decision notes, and timestamps.
* **Giveaways & Message Activity:** Giveaway metadata, participant user IDs, winner claim statuses, linked ticket IDs, templates, schedules, and **message count totals only** (daily, weekly, monthly, and all-time counts per user ID) used solely for giveaway entry requirements. **Regular chat message content is not permanently stored.**
* **Welcomer, Auto-Responder & Repeater:** Welcome/leave message templates, custom welcome card background image (uploaded by server admins), milestone messages, join auto-role IDs, auto-responder trigger/response rules, and scheduled repeat message jobs.

## 2. How Data Is Used
Collected data is used strictly to:
* Deliver the Bot's security, moderation, ticketing, application, giveaway, welcoming, and automation features.
* Enforce configured server rules, cooldowns, whitelists, and eligibility checks.
* Prevent spam, raids, and abuse of the Bot.

We do **not** sell, rent, trade, or share your data with third parties for advertising, profiling, or marketing.

## 3. Data Storage and Security
* All persistent data is stored locally in per-server SQLite databases on the Bot's host environment.
* Temporary in-memory windows (used for spam/Antinuke rate tracking and command cooldowns) are cleared automatically over time and on restart.
* Access to the host environment and bot credentials is restricted to the developer. While reasonable precautions are taken, no online service can guarantee complete security.

## 4. Data Retention and Deletion
* **Automatic Cleanup:** Per-server backups are capped at the latest 5 snapshots. In-memory caches and pending queues are cleared when the Bot is removed from a server.
* **Server Removal & Erasure Requests:** Server owners or users may request deletion of stored server or personal data at any time by emailing the contact below with the relevant Discord **User ID** and/or **Server ID**. Valid requests are typically processed within 30 days.

## 5. Third-Party Services
The Bot operates on the **Discord API** and runs on cloud bot hosting infrastructure. Your use of Discord is governed by Discord's own [Privacy Policy](https://discord.com/privacy).

## 6. Children's Privacy
The Bot is not intended for users under 13 years of age (or the minimum digital consent age in their jurisdiction), and we do not knowingly collect data from them.

## 7. Changes to This Policy
This Privacy Policy may be updated as features change. The **Last Updated** date at the top indicates the most recent version.

## 8. Contact
For privacy questions or data deletion requests:
* **Email:** paradox8239@gmail.com
* **GitHub:** https://github.com/paradox8239-k2
