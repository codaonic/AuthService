export class ApiError extends Error {
  status: number;
  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const resp = await fetch(`/admin/api${path}`, {
    ...init,
    credentials: "include",
    headers: { "Content-Type": "application/json", ...(init?.headers ?? {}) },
  });

  if (!resp.ok) {
    let detail = resp.statusText;
    try {
      const body = await resp.json();
      if (typeof body.detail === "string") detail = body.detail;
    } catch {
      /* no JSON body */
    }
    throw new ApiError(resp.status, detail);
  }

  if (resp.status === 204) return undefined as T;
  return (await resp.json()) as T;
}

export const api = {
  get: <T>(path: string) => request<T>(path),
  post: <T>(path: string, body?: unknown) =>
    request<T>(path, { method: "POST", body: body === undefined ? undefined : JSON.stringify(body) }),
  patch: <T>(path: string, body?: unknown) =>
    request<T>(path, { method: "PATCH", body: body === undefined ? undefined : JSON.stringify(body) }),
  put: <T>(path: string, body?: unknown) =>
    request<T>(path, { method: "PUT", body: body === undefined ? undefined : JSON.stringify(body) }),
  delete: <T>(path: string) => request<T>(path, { method: "DELETE" }),
};

export interface Admin {
  id: string;
  email: string;
  must_change_password: boolean;
  mfa_enabled?: boolean;
}

export interface Pool {
  id: string;
  name: string;
  /** New apps added to this group start with access restricted. */
  restrict_new_apps?: boolean;
  /** Only in the /pools listing. */
  user_count?: number;
}

export interface Resource {
  resource_id: string;
  name: string;
  metadata_url: string | null;
  /** Access tokens issued for it over the last 30 days (only in the listing). */
  tokens_30d?: number;
  enabled: boolean;
  /** Anyone getting a token for it must have verified their email. */
  require_verified_email: boolean;
}

export interface SystemEndpoints {
  issuer: string;
  authorization_endpoint: string;
  token_endpoint: string;
  registration_endpoint: string;
  userinfo_endpoint: string;
  revocation_endpoint: string;
  end_session_endpoint: string;
  jwks_uri: string;
  prm_endpoint: string;
  openid_configuration: string;
  oauth_authorization_server: string;
  auth_widget_js: string;
  auth_elements_js: string;
}

export interface Client {
  id: string;
  client_id: string;
  client_name: string | null;
  client_type: string;
  registration_method: string;
  application_type: string;
  redirect_uris: string[];
  grant_types: string[];
  allowed_scope: string;
  allow_signup: boolean;
  enabled: boolean;
  mtls_cert_thumbprint: string | null;
  logo_url: string | null;
  brand_color: string | null;
  restrict_access: boolean;
  roles_enabled: boolean;
  allow_signup_role_selection: boolean;
  /** People must confirm their email before they get into this app. */
  require_verified_email: boolean;
  /** Nobody gets in without a code from an authenticator app. */
  require_mfa: boolean;
  /** When the secret a new one replaced stops working; null once it has. */
  previous_secret_expires_at: string | null;
  cimd_fetched_at: string | null;
  session_ttl_seconds: number;
  /** This app's own token lifetimes; 0 = the server's (given alongside). */
  access_token_ttl_seconds: number;
  refresh_token_ttl_seconds: number;
  server_access_token_ttl_seconds: number;
  server_refresh_token_ttl_seconds: number;
  post_logout_redirect_uris: string[];
  /** Extra sites, beyond its redirect URIs' sites, that may embed its sign-in. */
  embed_origins: string[];
  /** Every site that may embed its sign-in (redirect URI sites + embed_origins). */
  embed_allowed_origins: string[];
  /** Claim that carries this app's roles in its tokens. */
  roles_claim: string;
  /** OIDC back-channel logout URL for this app's server. */
  backchannel_logout_uri: string | null;
  /** New signups through this app join this team. */
  signup_team_id: string | null;
  pool_name: string | null;
  client_secret?: string;
}

export interface Team {
  id: string;
  name: string;
  description: string;
  parent_id: string | null;
  member_count: number;
  apps: { client_id: string; client_name: string | null }[];
  roles: { client_id: string; role: string }[];
}

export interface TeamMember {
  user_id: string;
  email: string;
  name: string;
  client_id: string;
  client_name: string | null;
  pool_name: string | null;
  expires_at: string | null;
  is_manager: boolean;
}

export interface AccessGrant {
  user_id: string;
  email: string;
  /** Access ends by itself then. */
  expires_at: string | null;
}

export interface AccessReview {
  client_id: string;
  restricted: boolean;
  people: {
    user_id: string;
    email: string;
    name: string;
    active: boolean;
    reasons: { kind: "open" | "direct" | "team"; label: string; expires_at?: string | null }[];
  }[];
}

export interface UserRoleRow {
  user_id: string;
  email: string;
  roles: string[];
}

export interface UserPage {
  items: AppUser[];
  total: number;
  page: number;
  page_size: number;
  pages: number;
}

export interface AppUser {
  id: string;
  email: string;
  username: string | null;
  first_name: string | null;
  last_name: string | null;
  phone: string | null;
  client_id: string;
  client_name: string | null;
  pool_name: string | null;
  status: string;
  email_verified: boolean;
  /** Two-step sign-in is on for this account. */
  mfa_enabled?: boolean;
}

export type Outcome = "success" | "warning" | "error";
export type OutcomeCounts = Record<Outcome, number>;

export interface AuditEvent {
  id: string | null;
  ts: number;
  time: string;
  level: string;
  outcome: Outcome;
  event: string;
  extra: Record<string, unknown>;
}

export interface HeldEmailLink {
  id: string;
  kind: "password_reset" | "email_verification" | "account_deletion";
  email: string;
  link: string;
  reason: "smtp_not_configured" | "smtp_failed";
  created: number;
  expires: number;
}

export interface DayCounts extends OutcomeCounts {
  /** Start of the day, seconds since the epoch (UTC). */
  day: number;
}

export interface DashboardData {
  counts: { pools: number; clients: number; resources: number; users: number };
  recent: AuditEvent[];
  week: { totals: OutcomeCounts; series: DayCounts[] };
  email_links: { smtp_configured: boolean; links: HeldEmailLink[] };
  pulse: { current: WeekPulse; previous: WeekPulse };
  attention: AttentionItem[];
}

export interface WeekPulse {
  sign_ins: number;
  people: number;
  sign_ups: number;
  failed: number;
}

export interface AttentionItem {
  level: "danger" | "warning" | "info";
  title: string;
  detail: string;
  to: string | null;
}

export interface Analytics {
  days: number;
  totals: OutcomeCounts;
  series: DayCounts[];
  applications: (OutcomeCounts & { client_id: string; client_name: string | null; total: number })[];
  users: (OutcomeCounts & { user: string; total: number })[];
  events: { event: string; outcome: Outcome; count: number }[];
}
