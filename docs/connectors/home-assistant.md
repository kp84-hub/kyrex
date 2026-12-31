# Home Assistant controls

By default this opt-in connection gives one existing Overwatcher access to one `switch.*`
entity. Open that Bot's Chat and ask for the switch by name. For example, use
“Is the desk lamp on?”, “Turn on the desk lamp”, or “Switch the desk lamp off”.
The Bot reports the state returned by Home Assistant. Compound requests,
relative toggles, scheduled actions and model-selected entity IDs are outside
this pilot.

## Optional discovery

After configuring the pilot, set `KYREX_HOME_ASSISTANT_DISCOVERY=1` once on the
cloud service. Keep the original switch settings for “Test Home Assistant”.
Discovery uses the same owner, Bot, proxy, grants and mode. In control mode,
this expands write access to eligible devices, including future additions.
Review the inventory in read-only mode first. Unset discovery to revert.

- Ask “List home devices” or “What lights are still on?”
- Try “Turn off the downstairs lights” or “Turn on the desk lamp and wall outlet”.
- For a name without a device type, say “Home Assistant, turn on Landing”.

Kyrex reads TV-class media players, lights, the original switch and outlet switches (outlet class or
ordinary switches named with a Plug or Outlet suffix, optionally numbered).
Use distinct friendly names and assign areas in Home Assistant. Groups with
member lists are excluded. “Everything downstairs” covers supported lights
outlets and TVs assigned to that area. “List my home devices” reads `/api/states` directly and omits room labels.
Room lookup uses a fixed template at
`/api/template`. If template access is disabled, the states fallback supports
names without areas. No per-device Railway settings are required.

Writes require a unique match for each name or a matching group of up to 20
available devices. Kyrex rechecks membership before dispatch and reports
unverified states separately. Check those devices before repeating a command.

## TV and lighting commands

With discovery and control enabled, the existing home:switch grant also
covers eligible TVs and lighting adjustments. Review this expanded access
before deploying. Read-only mode allows inventory and status queries.

- “What’s still on in the house?” and “Check my home devices” query live state.
- “Turn off Android TV”, “Mute the TV”, “Set TV volume to 25%”,
  “Pause the TV”, “Resume the TV” and “Launch Netflix on the TV”
  require a matching TV with the relevant capability. Use a unique name
  if several TVs are present. Remote-only entities are excluded.
- “Dim the living room lights to 30%”, “Make the fireplace bulb 1 blue”
  and “Set the lights to warm white” require compatible bulbs.

App launches use fixed package IDs for YouTube, Netflix, Prime Video,
Disney+, Plex, Kodi and Twitch. Availability depends on the TV and installed apps.
A successful service request can leave playback or app state unverified.
Unavailable bulbs block a group write. Check the integration in Home Assistant
before retrying. Device state alone cannot identify a Bluetooth problem.

Named TV requests use authenticated /api/states for selection and verification.
Use the exact friendly name for a specific set. Room groups still require area
access. If a TV lacks a device class, optionally set
KYREX_HOME_ASSISTANT_TV_ENTITY to its exact media_player entity ID.
This adds the unclassified player to discovery and eligible control groups.
Verify the device and its power capabilities first. Speakers, remote entities
and groups remain excluded. Clear the setting to remove the override.

## First setup or migration to a new gateway

Ask Kyrex “Is Kyrex ready for HomeClaw?” or “Check Home Assistant setup”.
This checks local configuration only. A configured address may still point
at your previous installation. Keep the old configuration backed up privately.

1. Before moving the connection, set `KYREX_HOME_ASSISTANT_MODE=read_only`
   on the Kyrex service and finish redeploying all workers. Confirm the
   setup reply says read-only once configuration is complete. This setting
   constrains the Kyrex adapter only. It does not change token permissions.
2. For HomeClaw, start with Ethernet and the factory installation. Change
   default credentials, check for updates and confirm local dashboard access.
   With Home Assistant Container, arrange Tailscale on the host separately.
   Verify support on your firmware before proceeding. Keep the dashboard
   and SSH off the public internet.
3. Add one low-risk outlet in Home Assistant. Verify its state locally.
   Follow the connection steps below, replacing any old address, token and
   entity binding together. Never paste credentials into Chat.
4. Say “Test Home Assistant”. This reads just the configured switch through
   the private proxy. Compare the answer with the new dashboard while the
   old host is offline. Repeat after a gateway restart.
5. Keep read-only mode until you want explicit switch commands. To opt in,
   set the mode to `control`, redeploy and follow the test below. Remove
   obsolete tokens and grants after verifying the migration.

For rollback, keep read-only mode and restore the previous private binding,
or disable the pilot as described below. Neither mode grants discovery,
lock control, camera access or permission to edit automations.

## Private network and credentials

1. Join the Home Assistant host to your Tailscale network and verify its
   dashboard opens at its Tailscale IPv4 address. Note whether the dashboard
   uses port `80` or `8123`.
2. In the same Railway environment as Kyrex, run the official
   `tailscale/tailscale` container as a private service, for example
   `home-assistant-tailscale`. Give it a dedicated tag and add a Tailnet grant
   for that identity to reach the Home Assistant machine on its dashboard's
   TCP port. Review existing Tailnet grants for broader access by the tag.
   Set `TS_USERSPACE=true`, `TS_OUTBOUND_HTTP_PROXY_LISTEN=:1055`,
   and `TS_AUTH_ONCE=true`. Set `TS_STATE_DIR` to the path of a persistent
   Railway volume and set `TS_AUTHKEY` as a sealed variable to enroll it.
   Keep the proxy on Railway private networking. It needs no public domain.
3. In Home Assistant, create a dedicated non-admin account with permission to
   use the switch. Generate a long-lived access token while signed in as that
   account. Home Assistant tokens carry the account's authority. The exact
   entity scope is enforced by Kyrex's adapter.
4. Set the following variables on the Kyrex service. Retrieve the owner and
   Bot ID from the signed-in Kyrex account and Bot list (`/api/bots`). Use the
   entity ID from the switch settings in Home Assistant.

| Variable | Value |
| --- | --- |
| `KYREX_HOME_ASSISTANT_OWNER` | Signed-in Kyrex owner identifier |
| `KYREX_HOME_ASSISTANT_BOT` | ID of the running Overwatcher |
| `KYREX_HOME_ASSISTANT_SWITCH_NAME` | Unique display name to use in commands |
| `KYREX_HOME_ASSISTANT_ENTITY` | Exactly one `switch.*` entity ID |
| `KYREX_HOME_ASSISTANT_URL` | `http://<home-assistant-tailscale-ip>` with `:8123` if applicable |
| `KYREX_HOME_ASSISTANT_PROXY` | `http://home-assistant-tailscale.railway.internal:1055` if using the service name above |
| `KYREX_HOME_ASSISTANT_TOKEN` | The dedicated account's token, stored as a sealed variable |
| `KYREX_HOME_ASSISTANT_MODE` | `read_only` for setup or `control` (legacy default when omitted). Other values block dispatch. |

In control mode, the owner, Bot and one-switch configuration opts in to direct reads and
explicit on/off commands. The current Bot policy can block either operation
with `home:read`, `home:switch` or a matching wildcard. A higher approval tier
blocks direct dispatch. Changing the binding invalidates queued commands.

## Test and disconnect

Start with a state question and compare the reply with the Home Assistant
dashboard. Then send one explicit command and verify the switch, then return it
to its original state. Replaying the same Chat submission opens the existing
task. The worker sends at most one on/off POST and checks the state afterward.
If Kyrex cannot verify the outcome, check the state before issuing a new command.

To disable the pilot, remove the owner setting and redeploy the Kyrex service.
Revoke the Home Assistant token and remove the Tailnet grant when retiring the
connection.

[Home Assistant REST API](https://developers.home-assistant.io/docs/api/rest/)
 · [Tailscale Docker settings](https://tailscale.com/docs/features/containers/docker/docker-params)
 · [Railway private networking](https://docs.railway.com/networking/private-networking)

## Optional Kyrex schedules on HomeClaw

This requires the existing private switch connector and a recent Home Assistant
with plural automation YAML keys and service responses. Leave the cloud flag
unset until local setup succeeds. Back up /config first. Use a dedicated HA
user whose token is held only by Kyrex. Anyone with that token can invoke
the local service directly and approve changes. Only allow individual lights
and low-risk outlets. Exclude groups, heaters, motors, door relays and any
device linked to sensitive actions through other automations.

From this repository on the Docker host, adjust the container name if needed.

```sh
docker exec homeassistant mkdir -p /config/custom_components
docker cp homeclaw/custom_components/kyrex_rules homeassistant:/config/custom_components/
docker exec homeassistant sh -c 'cd /config && test ! -e kyrex_rules.yaml && echo "[]" > kyrex_rules.yaml'
```

Add these top-level entries to /config/configuration.yaml. Keep existing
automation includes. Replace the example values with the dedicated token
owner's HA user ID and your own approved entity IDs.

```yaml
automation kyrex: !include kyrex_rules.yaml
kyrex_rules:
  user_id: "REPLACE_WITH_HA_USER_ID"
  entities:
    - light.porch
```

Check configuration in Developer Tools, then restart Home Assistant.
Verify kyrex_rules.manage appears in Actions. Set
`KYREX_HOME_ASSISTANT_AUTOMATIONS=1` on both Chat and the worker in
control mode and redeploy. Existing owner and Bot checks apply, including
policy restrictions on home:read, home:switch and home:automation.

In the connected Overwatcher Chat, try these messages in order.

1. List home automations
2. Create home automation turn on the porch at sunset and off at midnight
3. Review the complete proposed daily schedule in Home Assistant local time.
   Reply with the exact approval phrase in the same conversation within five
   minutes. **Reload stops all currently running HA automations.** Choose a quiet time.
4. Check home automations

Only Kyrex-managed schedules appear. Verify actual behavior in HA traces.
Use "Undo last automation" to preview the previous file or "Repair home
automations" to preview a reload of the current file. Both require approval.
Repair cannot fix malformed files or resolve conflicts with outside rules.
The integration owns kyrex_rules.yaml (JSON formatted YAML) and one
kyrex_rules.backup.json. Avoid concurrent manual edits. After timeouts or
failed verification inspect both files and active automations before retrying.
Removing the cloud flag stops authoring. Saved schedules continue locally
until disabled in HA or removed from configuration and reloaded.

### Motion, presence and weather

Optionally add a separate list of read-only inputs under the existing
`kyrex_rules:` key, at the same indentation as `entities:`. Use real entity
IDs from Developer Tools → States. Restart after updating the component and
configuration. Keep referenced sources configured while rules use them.

```yaml
  sources:
    - binary_sensor.back_porch_motion
    - person.keith
    - weather.home
```

Try one of these with your actual entity IDs or unique friendly names.

- Create home automation turn on the porch when back porch motion detects motion and after dark and Keith is home
- Create home automation turn on the porch when Keith arrives home and after sunset
- Create home automation turn off the porch when weather.home is sunny

The first state change triggers the rule. Up to three additional conditions
must all hold at that moment. A condition changing later does not trigger it.
After dark means sun.sun is below the horizon. A camera needs a separate
binary motion sensor. No video is accessed. Motion uses on, clears uses off.
Presence uses home or not_home (away excludes named zones). Weather uses
current rainy, sunny, snowy, cloudy, pouring, lightning or fog states.
Rules stay on unless you specify a shutoff or add an off rule. Review the resolved IDs before approval.

### Conversational drafts, timers and diagnostics

Try “Whenever back porch motion detects motion and after dark, turn the
porch on for 10 minutes” or “Could you set up an automation to turn on
the porch at sunset for 10 minutes?” Use your actual device names.
Before approving a single turn-on draft, say “Make the timer 15 minutes”.
Only the latest approval code works in that conversation.

Timers accept 1–180 whole minutes. A fresh qualifying trigger restarts
the countdown. The shutoff runs even if someone manually turned the device
on again. A restart or automation reload can cancel the pending shutoff.
Use only for low-risk lighting and outlets.

“Troubleshoot my home automations” checks current states, missing rules,
disabled rules, recorded trigger times, unavailable devices and unmet
conditions. To also report basic status for selected existing HA automations,
add `monitor: [automation.porch_lights]` under `kyrex_rules:` using your own
entity IDs and restart. These rules remain outside the managed file. Kyrex
does not edit them or read their traces. Current conditions cannot establish
what happened in the past.

### Inventory, edits, routine suggestions and home review

All features ship in the same component. The following optional keys go
inside the existing `kyrex_rules:` mapping. Enable only the ones you want.

```yaml
  inventory: true
  learn: true
  vacation: true
  cameras:
    - camera.back_porch
```

- **Discover my home** lists entity counts by domain and pages of 40 entity
  IDs with availability. It requires inventory opt-in. IDs can reveal names
  and locations in Chat. Discovery never adds control permissions.
- **List home automations** shows an eight-character ID per managed rule.
  Use **Explain home automation 12ab34cd**, **Edit home automation 12ab34cd
  to turn on porch at sunset for 20 minutes** or **Delete home automation
  12ab34cd** with a real ID. Review the full replacement and removal before
  approving. Re-list after an edit as IDs change. An active automation blocks
  approval until you request another preview. A run can still start between
  the check and reload. Choose a quiet time.
- **Review my home** checks managed clock schedules for overlapping actions
  including delayed shutoffs, unavailable configured entities and approved
  lights on for six hours. Solar, event and outside schedules are excluded
  from clock comparisons. **Why did light.porch change?** compares current
  context IDs with managed and monitored automations. Matches are leads.
  Consult HA traces for historical causes.
- **Suggest home automations** uses opt-in local learning. After an approved
  output changes in the same direction within the same clock hour on three
  distinct days in a rolling week, HA raises a persistent notification.
  Changes may be manual or automated. Review suggestions for duplicates.
  Learning stores entity, direction, hour and distinct dates locally in
  HA Store kyrex_rules.routines. Old dates are pruned on the next qualifying
  transition. Disabling learning stops collection and retains the stored file.
  Suggestions only enter Chat on request. They require separate approval.
- **Build camera dashboard** returns a dashboard JSON draft for the selected
  camera IDs. Create a separate manual dashboard and review permissions and
  the draft before using its raw configuration editor. No footage is sent
  to Chat. Existing dashboards remain untouched.
- To use vacation schedules, create a Toggle helper with ID
  `input_boolean.kyrex_vacation` in HA and enable the vacation option.
  Try **Create home automation in vacation mode turn on porch at sunset
  for 45 minutes**. Turn the helper on or off in HA. The condition is checked
  at trigger time. Turning the helper off does not cancel a running timer.
  Prefer a timed action so disabling vacation mode cannot skip a separate
  off rule.

This component owns only its separate rules file. Existing UI automations
can be monitored by ID. It does not rewrite external YAML, edit secrets,
install integrations, or apply recommendations on its own.

### First live check

After installing, use a test lamp and leave learning off initially. Confirm
that listing works, then preview a one-minute timer at a near-future time.
Verify no action before approval, check the automation in HA, observe both
lamp transitions and inspect the trace. Preview undo and confirm the test
rule disappears after approval. Check unrelated automations before enabling
additional devices. For local simulated tests run
`cd homeclaw && python3 -m unittest test_kyrex_rules`.

### Engineering tools

**Audit home automations** checks managed rules and the UI automations
listed in monitor. It maps runtime IDs to /config/automations.yaml locally.
It reports missing literal entity references and possible simultaneous clock
actions. **Why did light.porch change?** also lists static candidate callers.
Conditions, templates, scripts, device targets and complex branches can cause
false positives or omissions. Confirm using traces. Files over 1 MiB, YAML
aliases, custom tags and symlinks are skipped. External rules stay read-only.

For a replaced device, keep its old ID in entities, add the approved
replacement, restart and list rules. **Repair home automation 12ab34cd
using light.new_porch** previews a managed rule with its original triggers,
conditions and timer. Use a real short ID. Review, approve and verify the
replacement before removing the old ID. All remaining targets must be
available. Keep the old configuration if you need to undo.

For optional dashboard publishing, create a new /config/kyrex_cameras.yaml
with exactly this initial content. Never point it at an existing dashboard.

```json
{"views":[{"title":"Cameras","path":"cameras","cards":[]}]}
```

Set dashboard to true inside kyrex_rules alongside the approved cameras.
Merge the following under the existing lovelace mapping in configuration.yaml,
preserving other dashboards. Check configuration and restart.

```yaml
lovelace:
  dashboards:
    kyrex-cameras:
      mode: yaml
      title: Kyrex Cameras
      show_in_sidebar: true
      require_admin: true
      filename: kyrex_cameras.yaml
```

**Publish camera dashboard** previews the entire dedicated dashboard.
Review the cameras and approve using the exact code. Refresh and check the
cards. **Undo camera dashboard** previews the previous file. The current
file and restore target must only list cameras still approved in configuration.
The backup is kyrex_cameras.backup.json. Publishing checks saved content,
not stream availability. Build camera dashboard remains preview-only.

## Blink Plus announcements

Requires Blink Plus with start_live_view, stop_live_view and the live talk
endpoint (targeted version 1.6.0). Use the existing private Home Assistant
connector in control mode. The configured owner's running Overwatcher must
have direct home:read, home:switch and home:announce policy access. The
Home Assistant token must be able to control the selected cameras. Keep
the token in the existing connector. Select a shared speech voice in Kyrex
Voice settings. Device-only speech cannot generate server audio.

Set KYREX_HOME_ASSISTANT_SPEAKERS on Chat and worker to the same JSON
object mapping short lowercase room names to individual Blink Plus camera
IDs. Leave it unset to disable. Example for a first test:

    {"living room":"camera.lounge"}

Deploy the updated image (includes FFmpeg). Close other live sessions and
ask "Announce in the living room: Hello from Kyrex". Verify audible playback
before adding more rooms. Example with a second speaker:

    {"living room":"camera.lounge","playroom":"camera.play"}

Supported commands include:

- Tell everyone in the playroom that dinner is ready.
- Announce everywhere: Dinner is ready.
- Announce throughout the house that we are leaving in five minutes.

These explicit requests play immediately. Broadcast means all configured
rooms in order, up to eight. Use a colon, comma or the word "that" between
the destination and message. Speech is limited to 200 characters and
40 seconds. Each command uses the owner's saved provider and quota once.
The text remains in the ordinary chat/task history. No audio file is saved
by this connector. Blink uses cloud live view, which activates the camera
during playback. Only configure locations where that is appropriate.
This feature does not listen for wake words or return camera audio to Kyrex.

An accepted message means Blink Plus reported audio frames. It does not
prove the speaker was audible. The connector requests that the live hold
be released after each room. The hold also expires after 75 seconds.
Cancellation stops further sends between attempts or rooms. An in-flight
clip may finish. Check rooms before repeating an uncertain delivery.
