# Home Assistant switch pilot

This opt-in connection gives one existing Overwatcher access to one `switch.*`
entity. Open that Bot's Chat and ask for the switch by name. For example, use
“Is the desk lamp on?”, “Turn on the desk lamp”, or “Switch the desk lamp off”.
The Bot reports the state returned by Home Assistant. Compound requests,
relative toggles, scheduled actions and model-selected entity IDs are outside
this pilot.

## Private network and credentials

1. Join the Home Assistant OS machine to your Tailscale network and verify its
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

The owner, Bot and one-switch configuration opts in to direct reads and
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
