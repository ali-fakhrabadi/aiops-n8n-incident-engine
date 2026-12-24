# Threat model

Who might want something from this engine, what stops them, and what does not. The last
column is the reason this page exists: a defence nobody knows the limits of is trusted too
far.

## What is worth protecting

* **On-call's attention.** A page that does not arrive, or a hundred that do.
* **The operator's shell.** People paste what an incident message suggests.
* **What the logs say.** Customer data, internal host names, now and then a password.
* **The secrets**: the bot token, the signing key, the database passwords.

## Who can write into it

| Source | Trust |
|---|---|
| Alertmanager (ingest token) | May open incidents; its labels and annotations are still only data |
| Whoever can write a log line on a monitored host, which includes anonymous visitors of a web application | None |
| The model | None: it may be wrong, or doing what a log line told it |
| n8n (callback token) | May report deliveries, nothing else |
| Operators (API token) | May read incidents |

## Threats and defences

| Threat | Defence | What remains |
|---|---|---|
| A log line or a label tells the model what to say | Data blocks with markers the data cannot forge, a system message, a fixed output schema | The model may still obey. Nothing below relies on it not to |
| The model suggests a harmful command | An allowlist of read-only programs with checked arguments; the rest is withheld and counted | An allowed command can show sensitive data on the operator's own terminal (`docker inspect` prints a container's environment). The operator already has that access |
| A harmful command in the prose: summary, cause, next steps, a quoted log line | Text in backticks must pass the allowlist, and known destructive or download-and-run patterns are withheld; the message says that the next steps are unchecked | **A pattern list, not a proof.** An instruction in plain words ("empty the data directory") passes. Read, then think, then type |
| The analysis cites logs that do not exist | Quotes are compared with what the model was given | A true quote with a wrong conclusion |
| Credentials in log lines or annotations reach the database, the model or the chat | Redaction before storing, prompting, sending and logging, over several lines for private keys | Secrets without a telling name or shape: a bare password in a sentence, a customer's number. Use a local model, and keep sensitive workloads out of the route |
| A forged or changed webhook to n8n | A signed token bound to the payload's hash, the incident and the notification, valid for five minutes | Whoever reads `secrets/n8n_webhook_secret` can sign |
| Markup in a label fakes or hides part of a message | Everything is escaped before it goes to Telegram | |
| A flood of alerts | A limit on size, alerts per request and requests per minute; pages beyond the fifth in five minutes arrive silently | The token's holder can still open many incidents within the limits, and fill the model's queue |
| A malformed alert hides others | Each alert is checked alone; bad ones are counted, logged and alerted on | The malformed one itself is not an incident |
| n8n or Telegram fails in the middle | Claims, reports, timeouts and redelivery (see the README's retries) | **A message can arrive twice** when n8n dies between sending and reporting. That is deliberate: twice is a nuisance, never is an outage |
| Someone with the application's database role hides a trace | The timeline can only be added to; incidents and notifications cannot be deleted by that role | The role can still change an incident's current state. The schema owner and the superuser can change everything |
| Code escapes a Code node's sandbox | The runner is a container without secrets, on a network with only n8n | n8n's task broker is reachable from there |
| A poisoned dependency or image | Hashes for Python packages, digests for images, commit SHAs for actions, a vulnerability scan in CI | A release that was malicious from the start |

## Not covered

* **The host.** Whoever is root on it, or in the `docker` group, has everything.
* **TLS.** The ports listen on `127.0.0.1`. Publish them only behind a reverse proxy that adds
  TLS and authentication.
* **One token per operator.** The API token is shared, so the access log says what was read,
  not by whom.
* **Data retention.** Incidents, log lines included, are kept until someone deletes them.
