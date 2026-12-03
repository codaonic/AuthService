import { FormEvent, useEffect, useState } from "react";
import { useAdmin } from "../AdminContext";
import { AccountIcon } from "../components/Icons";
import { PasswordInput } from "../components/PasswordInput";
import { ActivityList } from "../components/ActivityList";
import { useToast } from "../components/ToastProvider";
import { api, ApiError, AuditEvent } from "../api";

export function Account() {
  const { admin, refresh } = useAdmin();
  const { show } = useToast();
  const [currentPassword, setCurrentPassword] = useState("");
  const [newPassword, setNewPassword] = useState("");
  const [confirmPassword, setConfirmPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [signIns, setSignIns] = useState<AuditEvent[] | null>(null);

  useEffect(() => {
    if (!admin?.email) return;
    api
      .get<AuditEvent[]>(`/audit?${new URLSearchParams({ q: admin.email, limit: "40" })}`)
      .then((events) => setSignIns(events.filter((e) => e.event.startsWith("admin_login")).slice(0, 8)));
  }, [admin?.email]);

  const onSubmit = async (e: FormEvent) => {
    e.preventDefault();
    setError(null);
    if (newPassword !== confirmPassword) {
      setError("The two new passwords don't match");
      return;
    }
    setSubmitting(true);
    try {
      await api.post("/account/password", {
        current_password: currentPassword,
        new_password: newPassword,
        confirm_password: confirmPassword,
      });
      setCurrentPassword("");
      setNewPassword("");
      setConfirmPassword("");
      show("Password changed");
      await refresh();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Something went wrong");
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <>
      <div className="header">
        <div className="header__title-row">
          <span className="header__icon">
            <AccountIcon />
          </span>
          <h1 className="title">Account</h1>
        </div>
      </div>
      <p className="lead">
        You're signed in to this console as <strong>{admin?.email}</strong>.
      </p>

      <div className="account-grid">
        <section className="panel">
          <h2 className="panel__title">Change your password</h2>
          <p className="panel__hint" style={{ marginTop: 6 }}>
            At least 12 characters, and not a common one. Other people's passwords are changed from the Users page.
          </p>
          {error && <div className="alert alert--error">{error}</div>}
          <form onSubmit={onSubmit}>
            <div className="field">
              <label htmlFor="current_password">Current password</label>
              <PasswordInput
                id="current_password"
                required
                autoComplete="current-password"
                value={currentPassword}
                onChange={(e) => setCurrentPassword(e.target.value)}
              />
            </div>
            <div className="field">
              <label htmlFor="new_password">New password</label>
              <PasswordInput
                id="new_password"
                required
                minLength={8}
                autoComplete="new-password"
                value={newPassword}
                onChange={(e) => setNewPassword(e.target.value)}
              />
            </div>
            <div className="field">
              <label htmlFor="confirm_password">New password again</label>
              <PasswordInput
                id="confirm_password"
                required
                minLength={8}
                autoComplete="new-password"
                value={confirmPassword}
                onChange={(e) => setConfirmPassword(e.target.value)}
              />
            </div>
            <button type="submit" className="btn btn--primary" disabled={submitting}>
              {submitting ? "Changing…" : "Change password"}
            </button>
          </form>
        </section>

        <TwoStepCard />

        <section className="panel">
          <h2 className="panel__title">Your recent sign-ins</h2>
          <p className="panel__hint" style={{ marginTop: 6 }}>
            Sign-ins to this console with your email. If one wasn't you, change your password.
          </p>
          {signIns === null ? (
            <p className="field__hint">Loading…</p>
          ) : signIns.length === 0 ? (
            <p className="chart-empty">None recorded yet.</p>
          ) : (
            <ActivityList events={signIns} compact />
          )}
        </section>
      </div>
    </>
  );
}

function TwoStepCard() {
  const { show } = useToast();
  const [state, setState] = useState<{ enabled: boolean; recovery_left: number } | null>(null);
  const [setup, setSetup] = useState<{ secret: string; qr_svg: string } | null>(null);
  const [codes, setCodes] = useState<string[] | null>(null);
  const [password, setPassword] = useState("");
  const [code, setCode] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const load = () => api.get<{ enabled: boolean; recovery_left: number }>("/account/mfa").then(setState);
  useEffect(() => {
    load();
  }, []);

  const run = async (fn: () => Promise<void>) => {
    setBusy(true);
    setError(null);
    try {
      await fn();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Something went wrong");
    } finally {
      setBusy(false);
    }
  };

  const start = (e: FormEvent) => {
    e.preventDefault();
    run(async () => {
      setSetup(await api.post("/account/mfa/setup", { current_password: password }));
      setPassword("");
    });
  };
  const enable = (e: FormEvent) => {
    e.preventDefault();
    run(async () => {
      const r = await api.post<{ recovery_codes: string[] }>("/account/mfa/enable", { code });
      setCodes(r.recovery_codes);
      setSetup(null);
      setCode("");
      show("Two-step sign-in is on");
      await load();
    });
  };
  const disable = (e: FormEvent) => {
    e.preventDefault();
    run(async () => {
      await api.post("/account/mfa/disable", { current_password: password, code });
      setPassword("");
      setCode("");
      setCodes(null);
      show("Two-step sign-in is off");
      await load();
    });
  };
  const renew = () =>
    run(async () => {
      const r = await api.post<{ recovery_codes: string[] }>("/account/mfa/recovery-codes", { current_password: password });
      setCodes(r.recovery_codes);
      setPassword("");
      await load();
    });

  return (
    <section className="panel">
      <h2 className="panel__title">Two-step sign-in</h2>
      <p className="panel__hint" style={{ marginTop: 6 }}>
        {state?.enabled
          ? `On. ${state.recovery_left} recovery code${state.recovery_left === 1 ? "" : "s"} left.`
          : "Ask for a code from an authenticator app at every sign-in."}
      </p>
      {error && <div className="alert alert--error">{error}</div>}

      {codes && (
        <div className="alert">
          <strong>Save these recovery codes.</strong> Each works once. They won't be shown again.
          <pre className="recovery-codes">{codes.join("\n")}</pre>
        </div>
      )}

      {state === null ? null : setup ? (
        <form onSubmit={enable}>
          <p className="field__hint" style={{ marginBottom: 8 }}>Scan with your authenticator app, then enter its code.</p>
          <div className="mfa-qr" dangerouslySetInnerHTML={{ __html: setup.qr_svg }} />
          <p className="field__hint">
            Key: <code>{setup.secret}</code>
          </p>
          <div className="field">
            <label htmlFor="mfa-code">Code</label>
            <input id="mfa-code" required autoFocus autoComplete="one-time-code" inputMode="numeric" maxLength={6} value={code} onChange={(e) => setCode(e.target.value)} />
          </div>
          <button type="submit" className="btn btn--primary" disabled={busy}>
            Turn on
          </button>
        </form>
      ) : state.enabled ? (
        <form onSubmit={disable}>
          <div className="field">
            <label htmlFor="mfa-password">Current password</label>
            <PasswordInput id="mfa-password" required autoComplete="current-password" value={password} onChange={(e) => setPassword(e.target.value)} />
          </div>
          <div className="field">
            <label htmlFor="mfa-off-code">Code or recovery code</label>
            <input id="mfa-off-code" autoComplete="one-time-code" value={code} onChange={(e) => setCode(e.target.value)} />
          </div>
          <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
            <button type="button" className="btn btn--secondary" disabled={busy || !password} onClick={renew}>
              New recovery codes
            </button>
            <button type="submit" className="btn btn--ghost" disabled={busy || !code}>
              Turn off
            </button>
          </div>
        </form>
      ) : (
        <form onSubmit={start}>
          <div className="field">
            <label htmlFor="mfa-start-password">Current password</label>
            <PasswordInput id="mfa-start-password" required autoComplete="current-password" value={password} onChange={(e) => setPassword(e.target.value)} />
          </div>
          <button type="submit" className="btn btn--primary" disabled={busy}>
            Set up
          </button>
        </form>
      )}
    </section>
  );
}
