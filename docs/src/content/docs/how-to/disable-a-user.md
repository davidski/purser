---
title: Disable a user
description: Take away someone's access to your Purser without losing anything they entered, know what stops and what to check, and let them back in later.
---

When someone should no longer have access to your Purser, disable them. They
are signed out everywhere at once and cannot get back in, and everything they
entered stays, with their name on it. Purser does not delete people: that
would take their name off the history.

## Disable someone

You need to be an administrator, signed in yourself: an API token cannot do
this. In **Settings, Users**, choose **Disable…** in the **⋯** menu on the
person's row. Purser names the API tokens that stop, and asks you to confirm.
Over the API it is `POST /users/{user_id}/disable`.

Nobody can disable their own account, so an administrator who can sign in
always remains.

## What stops

- **Every browser and app** they are signed in on. An open page returns to the
  sign-in form without a click.
- **Every way to sign in**: their password, single sign-on, and a one-time
  code. Their password ends for good.
- **Every API token of theirs**, for good, with the agents, scripts and event
  subscriptions that use it. Only administrators have API tokens. To keep an
  agent running when you disable an administrator, first create a new token for
  it under your own account.

A request that was already running when you disable someone can still finish,
unless it changes who has access to Purser or where Purser sends data: that is
refused.

## What stays

Transactions, notes, budgets, rules, bank connections and settings are the
household's, and nothing about them changes. The audit log keeps every row.

## What to check afterwards

- **An agent a member uses.** A member cannot create an API token, so their
  agent works with one an administrator gave them. That token keeps working.
  The administrator who created it revokes it in **Settings, Agents & API**;
  the list there shows each administrator only their own tokens.
- **Webhooks an administrator set up** keep sending. Check in
  **Settings, Agents & API** (the **Events** tab) that each one goes to an
  address you know.
- **What else an administrator can have changed**: people they added and the
  one-time codes they were given (**Settings, Users**), and the single sign-on
  settings (**Settings, Security**).
- **Your single sign-on provider.** Remove the person there too. Purser refuses
  a disabled person it recognizes: by their linked identity, or else by their
  email. Someone who never signed in with single sign-on here, or whose link an
  administrator removed with **Unlink SSO…**, and whose email at the provider
  has changed since, is a new person to Purser. If
  [new accounts are created automatically](../oidc/#who-gets-in), they could
  come back as a new member.

## Let them back in

In **Settings, Users**, choose **Enable…** in the **⋯** menu on their row
(`POST /users/{user_id}/enable`). You get a one-time code to give them, and
they choose a new password with it, as in
[Forgot your password](../forgot-password/#set-the-new-password). If they are
linked to single sign-on, that works again without the code. Someone who signs
in only through single sign-on gets no code.

Nothing else comes back: they sign in again on each device, and an
administrator creates new API tokens.

### On the computer Purser runs on

If no administrator can sign in to do it, whoever runs Purser can:

```bash
docker compose exec purser purser reset-password you@example.com --enable
```

It enables the person and prints their one-time code. Without `--enable` the
command changes nothing for a disabled person and says so.

While a code from this command is waiting to be used, an administrator cannot
enable that person in the app. Run the command again with `--enable`, or wait
the hour until the code lapses.

## What is recorded

The audit log has a `user.disable` row with how many sign-ins and API tokens
ended, one `token.revoke` row for each token, and a `user.enable` row when they
are let back in. A refused single sign-on is `auth.login_failed` with the
reason `disabled`.
