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
