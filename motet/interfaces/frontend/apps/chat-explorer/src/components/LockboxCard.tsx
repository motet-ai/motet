/**
 * Motet - Chat Explorer - Lockbox Card
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-08
 *
 * Description:
 *     The card a thread shows when a tool call could not use the person's
 *     lockbox entry (the turn's ``auth_required``). It offers the one
 *     action that fixes the state it was answered with:
 *
 *     - Connect, when the person has no entry. For a service they sign in
 *       to, the button opens the sign-in window; for a sign-in the
 *       organization defined, the card first says whose it is, where the
 *       person signs in and where their access is sent
 *       ("Added by acme · signs in at login.crm.example · sent to
 *       api.crm.example"). For a service that takes
 *       a token, the card itself holds the service's help text and a token
 *       field; saving there also allows this server in this project.
 *     - Allow, when they have an entry and have not allowed this server to
 *       use it in this project. One click, nothing to paste.
 *     - Reconnect, when the entry stopped working: sign in again, or paste
 *       a new token.
 *
 *     Once done, the card says who it connected as and asks the person to
 *     retry. A call that runs as no person gets the explanation and no
 *     button.
 *
 *     When the agent asked for an account for a command of its own code
 *     (the answer's use is this chat's code, or the person's own workspace
 *     the chat works in), the card's one action also gives that code the
 *     entry, read only: Give access for an entry the person has, the token
 *     field for one they do not. When the agent asked because a command
 *     was refused for its level, the card instead asks whether that code
 *     may change things as the person: one button, "Allow read and write
 *     for this chat" (or this workspace), which writes that code's own use
 *     at read and write; the message says what that lets the agent do.
 *
 *     When the use is one of the person's schedules (the agent asked for
 *     a schedule whose runs need an account), Allow has two buttons, read
 *     only and read and write, and the message names the schedule. Code in
 *     a scheduled run uses no account until its person allows that
 *     schedule. For a schedule that changed since the person allowed it,
 *     the heading and the buttons say so (Allow again), and the card's
 *     request tells the API the person approves what it runs now.
 *
 *     When the use is a skills bundle's (the answer's ``bundle_type`` is
 *     ``skills``), Allow says what it means: the bundle and its
 *     publisher, the hosts its skills act as the person at, the level its
 *     installed version declares, that the agent can run any command in
 *     that skill's workspace as the person, and that the scripts never
 *     see the value. Its button allows the declared level; a bundle that
 *     may write has a second button that holds it to read only. The card
 *     asks the lockbox what the bundle asks for, and draws from the
 *     answer's own facts until the lockbox has answered; when neither
 *     says, it sends the person to their Lockbox and offers no button.
 *
 *     When a skills bundle needs scopes the person's sign-in does not hold
 *     (``needs_scopes``), the message names them and Reconnect asks for
 *     the ones the service's sign-in offers. With none of those the card
 *     says the sign-in does not offer them and has no button.
 *
 *     The answer says how the entry is made (``kind``). When it does not,
 *     and names no sign-in either, the card asks the lockbox what the
 *     service takes and draws the token field for one that takes a token;
 *     if the lockbox cannot be asked it sends the person to their Lockbox.
 *     A service that takes a token gets the token field. When the lockbox
 *     says the platform also offers the service's sign-in (GitHub with the
 *     platform's GitHub App), the card puts that sign-in first, with what
 *     a sign-in reaches, and the token field behind "or paste a token"; a
 *     sign-in made there allows this use as saving the token would.
 *
 * Dependencies:
 *     - @motet/client: cardPlan, skillsAllow and connectedWords
 *       (what the card says and does), saveToken, setUse, showEntry
 *     - @motet/ui-common/components/lockbox: TokenField
 *
 * Usage:
 *     <LockboxCard auth={msg.meta.auth_required} signedIn={Boolean(authorizedInfo)} darkMode={darkMode}
 *       getHeaders={() => buildHeaders(auth)}
 *       onSignIn={(endpoint, serviceId) => openOAuthPopup(endpoint, serviceId, messageId, conversationId)} />
 *
 * Notes:
 *     - The buttons wrap onto lines of their own, and a long label wraps
 *       inside its button (``CARD_BUTTONS``, ``CARD_BUTTON``), so no label
 *       is cut off in a narrow chat column.
 *     - A token is sent once, when Connect is pressed; the field is
 *       cleared and the page keeps nothing.
 *     - A token saved from the card is for all the person's projects,
 *       unless this project already has its own entry, which it replaces.
 *     - The card is drawn from the turn's ``auth_required`` frame, so it
 *       lasts while the thread stays open. A reloaded conversation shows
 *       the turn's stored text instead, which names the action and points
 *       at the Lockbox.
 */
import { useEffect, useRef, useState, type CSSProperties } from "react";
import { Button, Typography } from "antd";
import {
  OR_PASTE_A_TOKEN, WHAT_THIS_ALLOWS, addedByLine, cardBody, cardPlan, connectedWords, openLockboxWords, signInBeside,
  skillsAllow, skillsFacts, skillsUnknownWords, type AuthRequired, saveToken, setUse, showEntry, type AccessLevel,
  type EntryKind, type LockboxAsker,
} from "@motet/client";
import { TokenField, withCode } from "@motet/ui-common/components/lockbox";

const { Text } = Typography;

/**
 * The card's buttons sit in a row that wraps, and a label longer than the chat column wraps inside its button, so
 * the whole label shows at any width ("Allow read and write for this chat").
 */
export const CARD_BUTTONS: CSSProperties = { display: "flex", flexWrap: "wrap", gap: 8, maxWidth: "100%" };
export const CARD_BUTTON: CSSProperties = {
  whiteSpace: "normal", height: "auto", minHeight: 32, maxWidth: "100%", textAlign: "left", overflowWrap: "anywhere",
};

export interface LockboxCardProps {
  /** The turn's ``auth_required``. */
  auth: AuthRequired;
  /** True once the sign-in this card started has finished in its window. */
  signedIn: boolean;
  darkMode: boolean;
  /** The page's request headers, read at each call. */
  getHeaders: () => Record<string, string>;
  /** Open the sign-in window; called inside the click. */
  onSignIn: (endpoint: string, serviceId: string) => void;
}

const errorText = (error: unknown) => (error instanceof Error ? error.message : String(error));

export function LockboxCard({ auth, signedIn, darkMode, getHeaders, onSignIn }: LockboxCardProps) {
  const plan = cardPlan(auth);
  const makesEntry = plan.action === "connect" || plan.action === "reconnect";
  // A token's help text and where the entry is, and, for an answer that did not say its kind, what the service takes.
  const asksLockbox = makesEntry && plan.kind !== "sign_in";
  const [done, setDone] = useState<{ account: string; access?: AccessLevel } | null>(null);
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState("");
  // What the lockbox says of the service. ``kinds`` is undefined until it answers and null when it could not.
  const [service, setService] = useState<{
    help: string; ownEntry: boolean; kinds: EntryKind[] | null | undefined; reach: string;
  }>({ help: "", ownEntry: false, kinds: undefined, reach: "" });
  // The person chose the service's sign-in in place of the token field: once it finishes, this use is allowed too.
  const [signedInHere, setSignedInHere] = useState(false);
  // "What this allows" opened, and the token field opened under a sign-in ("or paste a token").
  const [cautionOpen, setCautionOpen] = useState(false);
  const [pasting, setPasting] = useState(false);
  // For a sign-in the organization defined: whose it is and where the person signs in, said before the button.
  const [whose, setWhose] = useState("");
  // What asks for the entry, for a skills bundle's Allow: undefined until the lockbox answers, null when it could not.
  const [askedBy, setAskedBy] = useState<LockboxAsker[] | null | undefined>(undefined);
  const headersRef = useRef(getHeaders);
  headersRef.current = getHeaders;
  const body = cardBody(plan, service.kinds);
  const asksWhatBundleWants = plan.skills && plan.action === "allow";
  const skillsAsker = asksWhatBundleWants ? skillsFacts(auth, plan.consumer, askedBy) : undefined;
  const skills = skillsAsker ? skillsAllow(plan, skillsAsker, auth.reason === "bundle_asks_more") : undefined;

  useEffect(() => {
    if (!asksWhatBundleWants) return;
    let live = true;
    showEntry({ headers: headersRef.current() }, plan.entry)
      .then((row) => { if (live) setAskedBy(row.asked_by ?? []); })
      .catch(() => { if (live) setAskedBy(null); });
    return () => { live = false; };
  }, [asksWhatBundleWants, plan.entry]);

  useEffect(() => {
    if (!makesEntry || !plan.entry.startsWith("org_")) return;
    let live = true;
    showEntry({ headers: headersRef.current() }, plan.entry)
      .then((row) => { if (live) setWhose(addedByLine(row)); })
      .catch(() => { if (live) setWhose(""); });
    return () => { live = false; };
  }, [makesEntry, plan.entry]);

  useEffect(() => {
    if (!asksLockbox) return;
    let live = true;
    showEntry({ headers: headersRef.current() }, plan.entry)
      .then((row) => {
        if (live) {
          setService({ help: row.help, ownEntry: row.scope === "project", kinds: row.kinds,
            reach: row.sign_in_reach ?? "" });
        }
      })
      // A token field works without the help text; a card that could not learn its kind sends the person to the Lockbox.
      .catch(() => { if (live) setService((known) => ({ ...known, kinds: null })); });
    return () => { live = false; };
  }, [asksLockbox, plan.entry]);

  // A finished sign-in: ask who it connected as. A sign-in chosen in place of the token field allows this use as
  // saving the token would have (a sign-in allows only its own server by itself).
  useEffect(() => {
    if (!signedIn) return;
    let live = true;
    const allowsUse = signedInHere && plan.consumer !== `mcp:${plan.entry}`;
    const allowed = allowsUse
      ? setUse({ headers: headersRef.current() }, plan.entry, plan.consumer, true, plan.allowAccess, { approveChanged: plan.approveChanged })
      : Promise.resolve();
    allowed
      .then(() => showEntry({ headers: headersRef.current() }, plan.entry))
      .then((row) => { if (live) setDone({ account: row.account, access: allowsUse ? plan.allowAccess : undefined }); })
      .catch((error) => {
        if (!live) return;
        if (allowsUse) setFailure(errorText(error));
        setDone({ account: "" });
      });
    return () => { live = false; };
  }, [signedIn, signedInHere, plan.entry, plan.consumer, plan.allowAccess, plan.approveChanged]);

  const act = async (action: () => Promise<{ account?: string } | unknown>, access?: AccessLevel) => {
    setBusy(true);
    setFailure("");
    try {
      const answer = await action();
      const account = answer && typeof answer === "object" && "account" in answer ? String(answer.account || "") : "";
      setDone({ account, access });
    } catch (error) {
      setFailure(errorText(error));
    } finally {
      setBusy(false);
    }
  };

  if (done || signedIn) {
    return (
      <div role="status" style={{
        padding: "12px", margin: "8px 0", borderRadius: "8px",
        background: darkMode ? "#162312" : "#f6ffed", border: `1px solid ${darkMode ? "#49aa19" : "#b7eb8f"}`,
      }}>
        <span style={{ color: darkMode ? "#95de64" : "#389e0d", fontWeight: "bold" }}>
          {connectedWords(plan, done?.account ?? "", done?.access)}
        </span>
      </div>
    );
  }

  const ink = darkMode ? "#ffd666" : "#ad6800";
  const caution = skills ? skills.caution : plan.caution;
  return (
    <div style={{
      padding: "12px", margin: "8px 0", borderRadius: "8px",
      background: darkMode ? "#2a2a00" : "#fffbe6", border: `1px solid ${darkMode ? "#d4b106" : "#ffe58f"}`,
    }}>
      <div style={{ color: ink, fontWeight: "bold", marginBottom: 4 }}>{skills ? skills.heading : plan.heading}</div>
      <span style={{ color: ink, display: "block", marginBottom: caution ? 2 : 8 }}>
        {withCode(skills ? skills.message : asksWhatBundleWants ? "" : plan.message)}
      </span>
      {caution ? (
        <div className="lockbox-card-caution" style={{ marginBottom: 8 }}>
          <Button type="link" size="small" style={{ padding: 0, height: "auto" }} aria-expanded={cautionOpen}
            onClick={() => setCautionOpen((shown) => !shown)}>
            {WHAT_THIS_ALLOWS}
          </Button>
          {cautionOpen ? <Text type="secondary" style={{ display: "block", marginTop: 4 }}>{caution}</Text> : null}
        </div>
      ) : null}
      {asksWhatBundleWants ? (
        skills ? (
          <div style={CARD_BUTTONS}>
            <Button type="primary" loading={busy} style={CARD_BUTTON}
              onClick={() => void act(
                () => setUse({ headers: headersRef.current() }, plan.entry, plan.consumer, true, skills.access, { approveChanged: plan.approveChanged }), skills.access)}>
              {skills.button}
            </Button>
            {skills.readOnly ? (
              <Button disabled={busy} style={CARD_BUTTON}
                onClick={() => void act(
                  () => setUse({ headers: headersRef.current() }, plan.entry, plan.consumer, true, skills.readOnly?.access, { approveChanged: plan.approveChanged }),
                  skills.readOnly?.access)}>
                {skills.readOnly.button}
              </Button>
            ) : null}
          </div>
        ) : askedBy === undefined ? (
          <Text type="secondary">{skillsUnknownWords(plan, false)}</Text>
        ) : (
          <Text strong>{skillsUnknownWords(plan, true)}</Text>
        )
      ) : body === "token" ? (
        <>
        {signInBeside(body, service.kinds) ? (
          <div style={{ marginBottom: 8 }}>
            {service.reach ? <Text type="secondary" style={{ display: "block", marginBottom: 6 }}>{service.reach}</Text> : null}
            <div style={{ ...CARD_BUTTONS, alignItems: "center" }}>
              <Button type="primary" style={CARD_BUTTON} onClick={() => {
                setSignedInHere(true);
                onSignIn(`/api/v1/oauth/${encodeURIComponent(plan.entry)}/initiate`, plan.serviceId);
              }}>
                {plan.action === "reconnect" ? `Sign in to ${plan.title} again` : `Sign in to ${plan.title}`}
              </Button>
              {pasting ? null : (
                <Button type="link" size="small" style={{ padding: 0 }} onClick={() => setPasting(true)}>
                  {OR_PASTE_A_TOKEN}
                </Button>
              )}
            </div>
          </div>
        ) : null}
        {!signInBeside(body, service.kinds) || pasting ? (
          <TokenField
            title={plan.title}
            help={service.help}
            busy={busy}
            saveLabel={plan.action === "reconnect" ? "Reconnect" : "Connect"}
            onSave={(token) => void act(() => saveToken({ headers: headersRef.current() }, plan.entry, token, { everyProject: !service.ownEntry, allow: plan.consumer, approveChanged: plan.approveChanged }))}
          />
        ) : null}
        </>
      ) : body === "allow" ? (
        <div style={CARD_BUTTONS}>
          <Button type="primary" loading={busy} style={CARD_BUTTON}
            onClick={() => void act(
              () => setUse({ headers: headersRef.current() }, plan.entry, plan.consumer, true, plan.allowAccess, { approveChanged: plan.approveChanged }), plan.allowAccess)}>
            {plan.button}
          </Button>
          {plan.alsoWrite ? (
            <Button disabled={busy} style={CARD_BUTTON}
              onClick={() => void act(
                () => setUse({ headers: headersRef.current() }, plan.entry, plan.consumer, true, plan.alsoWrite?.access, { approveChanged: plan.approveChanged }),
                plan.alsoWrite?.access)}>
              {plan.alsoWrite.button}
            </Button>
          ) : null}
        </div>
      ) : body === "sign_in" ? (
        <>
          {whose ? <Text type="secondary" style={{ display: "block", marginBottom: 8 }}>{whose}</Text> : null}
          <Button type="primary" style={CARD_BUTTON} onClick={() => onSignIn(plan.signInEndpoint, plan.serviceId)}>
            {plan.button}
          </Button>
        </>
      ) : body === "ask_lockbox" ? (
        <Text type="secondary">Checking how {plan.title} is connected…</Text>
      ) : body === "open_lockbox" ? (
        <Text strong>{openLockboxWords(plan.title, plan.action)}</Text>
      ) : null}
      {failure ? <div style={{ marginTop: 8 }}><Text type="danger">{failure}</Text></div> : null}
    </div>
  );
}
