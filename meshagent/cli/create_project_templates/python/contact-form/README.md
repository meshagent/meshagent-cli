# Python Contact Form

Shows a realistic app problem: a public form needs configuration, validation, and email delivery. MeshAgent provides the room mailbox path, deploy-time settings, and automatic sender mailbox creation, so beginners can see how real app settings get wired into a deployed service.

## Next Steps

1. Run locally:

   ```bash
   ./scripts/dev.sh
   ```

2. Deploy:

   ```bash
   CONTACT_FORM_TO=you@example.com ./scripts/deploy.sh
   ```

## Email Setup

SMTP STARTTLS verifies the server certificate and hostname before sending credentials or mail. For an SMTP server using a private certificate authority, add its CA certificate to the runtime trust store or set `SSL_CERT_FILE` to a trusted CA bundle.

Deploy uses `.meshagent/deploy.yaml` as a service template. The template injects `CONTACT_FORM_FROM` and `CONTACT_FORM_TO` into the service, and deploy creates or updates the public sender mailbox from `CONTACT_FORM_FROM`.

`./scripts/dev.sh` and `./scripts/deploy.sh` use the MeshAgent room picker when you do not pass a room. Set `CONTACT_FORM_TO` to the address that should receive submissions. Set `CONTACT_FORM_FROM` only when you want a specific sender mailbox on the MeshAgent mail domain. Sender mailboxes created by MeshAgent must use the active environment mail domain, such as `mail.meshagent.com` in production or `mail.meshagent.life` in the test environment; `CONTACT_FORM_TO` can be an external recipient address.

If deploy reports that the sender mailbox already routes to a different room, choose another room-specific local part.

Private MeshAgent recipient mailboxes require SMTP authentication with a MeshAgent participant token for the recipient project and room, with permission to send to its mail queue. The generated deployment and `meshagent room connect` provide `MESHAGENT_TOKEN`; you can also configure `SMTP_USERNAME` and `SMTP_PASSWORD` explicitly. Changing the envelope sender does not grant access. Ordinary internet mail without MeshAgent credentials can only reach a mailbox explicitly configured as public.
