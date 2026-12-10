# Post to LinkedIn from Kyrex Chat

Register the Kyrex OAuth app in the LinkedIn Developer Portal. Enable
**Sign In with LinkedIn using OpenID Connect** and **Share on LinkedIn**.
Register the HTTPS callback on the public Kyrex Chat origin, for example
`https://chat.example.invalid/api/connections/linkedin/callback`.

Set these deployment variables on Kyrex Cloud.

| Variable | Value |
| --- | --- |
| `KYREX_LINKEDIN_CLIENT_ID` | LinkedIn OAuth application ID |
| `KYREX_LINKEDIN_CLIENT_SECRET` | LinkedIn OAuth application secret |
| `KYREX_LINKEDIN_REDIRECT_URI` | Exact registered HTTPS callback |

Use the deployment secret store. Keep authorization callback query strings
out of proxy access logs. Kyrex uses its existing connector encryption key
for member grants and saved reviews.

1. Open **Kyrex Chat → Connections → LinkedIn**, then authorize the account on
   LinkedIn. Return to Chat after the connection is confirmed.
2. In Overwatcher or a regular Chat, send `Draft a LinkedIn post:` followed by
   the exact text. For a connections-only post, use
   `Draft a connections-only LinkedIn post:`.
3. Review the account, audience, and full text, then press **Publish to
   LinkedIn**. The review expires after 24 hours, or when the connection
   expires or changes. A new draft can replace text before you publish.
4. The review displays the link after LinkedIn returns a post receipt. If the
   outcome is unknown, check your LinkedIn activity before preparing another
   post. Reopening the review or repeating its approval cannot publish it
   again.

[LinkedIn Share API](https://learn.microsoft.com/en-us/linkedin/consumer/integrations/self-serve/share-on-linkedin)
