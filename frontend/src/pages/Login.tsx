import { FormEvent, useState } from "react";
import { useNavigate } from "react-router-dom";
import { useAdmin } from "../AdminContext";
import { PasswordInput } from "../components/PasswordInput";
import { AuthIcon } from "../components/AuthIcon";
import { Admin, api, ApiError } from "../api";

export function Login() {
  const { setAdmin } = useAdmin();
  const navigate = useNavigate();
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  // Shown once the password is right and two-step sign-in is on.
  const [needsCode, setNeedsCode] = useState(false);
  const [code, setCode] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);

  const onSubmit = async (e: FormEvent) => {
    e.preventDefault();
    setSubmitting(true);
    setError(null);
    try {
      const admin = await api.post<Admin>("/login", { email, password, code });
      setAdmin(admin);
      navigate("/admin");
    } catch (err) {
      if (err instanceof ApiError && err.message === "mfa_required") {
        setNeedsCode(true);
      } else {
        setError(err instanceof ApiError ? err.message : "Something went wrong");
      }
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div className="auth-page">
      <div className="auth-card">
        <div className="auth-card__icon">
          <AuthIcon size={52} />
        </div>
        <h1 className="auth-card__title">Admin sign in</h1>
        <p className="auth-card__subtitle">Manage your applications, users and sign-in settings.</p>
        {error && <div className="alert alert--error" role="alert">{error}</div>}
        <form onSubmit={onSubmit}>
          <div className="field">
            <label htmlFor="email">Email</label>
            <input
              id="email"
              type="email"
              required
              autoFocus
              autoComplete="username"
              value={email}
              onChange={(e) => setEmail(e.target.value)}
            />
          </div>
          <div className="field">
            <label htmlFor="password">Password</label>
            <PasswordInput
              id="password"
              required
              autoComplete="current-password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
            />
          </div>
          {needsCode && (
            <div className="field">
              <label htmlFor="code">Code from your authenticator app</label>
              <input
                id="code"
                required
                autoFocus
                autoComplete="one-time-code"
                placeholder="000000"
                value={code}
                onChange={(e) => setCode(e.target.value)}
              />
              <span className="field__hint">Or a recovery code.</span>
            </div>
          )}
          <button type="submit" className="btn btn--primary btn--block" disabled={submitting}>
            {submitting ? "Signing in…" : "Sign in"}
          </button>
        </form>
      </div>
    </div>
  );
}
