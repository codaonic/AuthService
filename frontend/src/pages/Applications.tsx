import { FormEvent, useEffect, useMemo, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { Modal } from "../components/Modal";
import { Badge } from "../components/Badge";
import { Menu } from "../components/Menu";
import { Switch } from "../components/Switch";
import { CopyableId } from "../components/CopyableId";
import { EmptyState } from "../components/EmptyState";
import { useConfirmDialog } from "../components/ConfirmDialog";
import { useToast } from "../components/ToastProvider";
import { AppsIcon, PlusIcon } from "../components/Icons";
import { IntegrationModal } from "../components/IntegrationModal";
import { Credentials } from "../components/Credentials";
import { LinkListInput } from "../components/LinkListInput";
import { api, ApiError, Client, Pool } from "../api";
import {
  appendLine,
  DurationUnit,
  durationSeconds,
  GRANT_LABELS,
  PostLogoutUrisField,
  QuickRedirects,
  SessionTimeoutField,
} from "./applicationFields";
import { displayName, ManageApplication } from "./ManageApplication";

type Preset = "website" | "mobile" | "browser" | "assistant" | "service";
const NEW_GROUP = "__new__";

/** How each kind of application signs in, shown under the choice. Every kind
 * uses the same flow (authorization code + PKCE); what differs is whether it
 * can keep a client secret -- only code running on your own server can. */
const PRESET_INFO: Record<Preset, { label: string; how: string; secret: boolean }> = {
  website: {
    label: "Website with its own server (Next.js, Django, Laravel, Express…)",
    how: "Signs in through the browser; your server exchanges the code using the client ID and client secret.",
    secret: true,
  },
  mobile: {
    label: "Mobile app (Android, iOS, Flutter, React Native)",
    how:
      "Opens sign-in in the system browser (Custom Tabs / ASWebAuthenticationSession) and returns to the app through its redirect. " +
      "No secret: anything inside an app can be extracted, so it proves itself with PKCE instead. " +
      "This is the standard for native apps (RFC 8252) and what Google Play and the App Store expect.",
    secret: false,
  },
  browser: {
    label: "Browser-only app with no server (React, Vue, Angular)",
    how: "Signs in through the browser with PKCE. No secret: code in a web page is public.",
    secret: false,
  },
  assistant: {
    label: "AI assistant, CLI or desktop tool (ChatGPT, Claude, an MCP client)",
    how: "Signs in through the browser with PKCE and returns to a local or app address. No secret.",
    secret: false,
  },
  service: {
    label: "Server-to-server: a backend calling your API, no person signs in",
    how: "Gets tokens with its client ID and client secret (client credentials).",
    secret: true,
  },
};

const PRESET_DEFAULTS: Record<Preset, { clientType: string; applicationType: string; grants: string[] }> = {
  website: { clientType: "confidential", applicationType: "web", grants: ["authorization_code", "refresh_token"] },
  mobile: { clientType: "public", applicationType: "native", grants: ["authorization_code", "refresh_token"] },
  browser: { clientType: "public", applicationType: "web", grants: ["authorization_code", "refresh_token"] },
  assistant: { clientType: "public", applicationType: "native", grants: ["authorization_code", "refresh_token"] },
  service: { clientType: "confidential", applicationType: "service", grants: ["client_credentials"] },
};


/** All applications, or with `group`, the applications inside one group --
 * the group page shows this under its own header. */
export function Applications({ group }: { group?: Pool } = {}) {
  const [clients, setClients] = useState<Client[] | null>(null);
  const [pools, setPools] = useState<Pool[] | null>(null);
  const [params, setParams] = useSearchParams();
  const [search, setSearch] = useState("");
  const [modalOpen, setModalOpen] = useState(false);
  const [created, setCreated] = useState<Client | null>(null);
  const [managing, setManaging] = useState<Client | null>(null);
  const [guideClient, setGuideClient] = useState<Client | null>(null);
  const [guideOpen, setGuideOpen] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const { confirm, dialog } = useConfirmDialog();
  const { show } = useToast();

  const [preset, setPreset] = useState<Preset>("website");
  const [clientId, setClientId] = useState("");
  const [redirectUris, setRedirectUris] = useState("");
  // The group the new application goes in: always set, never "none".
  const [groupChoice, setGroupChoice] = useState(group?.name ?? params.get("group") ?? "");
  const [newGroupName, setNewGroupName] = useState("");
  const [allowSignup, setAllowSignup] = useState(true);
  const [requireVerified, setRequireVerified] = useState(true);
  const [clientType, setClientType] = useState("confidential");
  const [grants, setGrants] = useState<string[]>(PRESET_DEFAULTS.website.grants);
  const [scope, setScope] = useState("");
  const [logoUrl, setLogoUrl] = useState("");
  const [brandColor, setBrandColor] = useState("");
  const [ttlEnabled, setTtlEnabled] = useState(true);
  const [ttlValue, setTtlValue] = useState("7");
  const [ttlUnit, setTtlUnit] = useState<DurationUnit>("days");
  const [postLogoutUris, setPostLogoutUris] = useState("");

  const load = () => api.get<Client[]>("/clients").then(setClients);

  useEffect(() => {
    load();
    if (!group) api.get<Pool[]>("/pools").then(setPools);
  }, []);

  // ?add=1 (from a group's page or the Dashboard) opens the form straight away.
  useEffect(() => {
    if (params.get("add")) {
      setModalOpen(true);
      params.delete("add");
      setParams(params, { replace: true });
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // Until something is picked: the first group, or a new one if none exist.
  useEffect(() => {
    if (group || groupChoice || pools === null) return;
    setGroupChoice(pools[0]?.name ?? NEW_GROUP);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [pools]);

  // Keep the drawer in sync with the underlying row after a toggle/save.
  useEffect(() => {
    if (managing) setManaging((prev) => clients?.find((c) => c.id === prev?.id) ?? null);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [clients]);

  const mine = group ? clients?.filter((c) => c.pool_name === group.name) : clients;

  const filtered = useMemo(() => {
    if (!clients) return clients;
    const inGroup = group ? clients.filter((c) => c.pool_name === group.name) : clients;
    const q = search.trim().toLowerCase();
    if (!q) return inGroup;
    return inGroup.filter(
      (c) => (c.client_name ?? "").toLowerCase().includes(q) || c.client_id.toLowerCase().includes(q),
    );
  }, [clients, search]);

  const applyPreset = (p: Preset) => {
    setPreset(p);
    const d = PRESET_DEFAULTS[p];
    setClientType(d.clientType);
    setGrants(d.grants);
    // Only websites get a sign-in limit by default; AI assistants, MCP
    // clients and services keep the standard rules unless switched on.
    setTtlEnabled(p === "website");
    if (p === "service") {
      setRedirectUris("");
      setAllowSignup(false);
    }
  };

  const resolvedPool = () => {
    if (group) return group.name;
    return groupChoice === NEW_GROUP ? newGroupName.trim() : groupChoice;
  };

  const toggleGrant = (g: string) => {
    setGrants((prev) => (prev.includes(g) ? prev.filter((x) => x !== g) : [...prev, g]));
  };

  const onSubmit = async (e: FormEvent) => {
    e.preventDefault();
    setSubmitting(true);
    setError(null);
    try {
      const result = await api.post<Client>("/clients", {
        client_id: clientId,
        client_name: clientId,
        client_type: clientType,
        redirect_uris: redirectUris,
        grant_types: grants,
        scope,
        application_type: PRESET_DEFAULTS[preset].applicationType,
        user_pool: resolvedPool(),
        allow_signup: allowSignup,
        require_verified_email: preset === "service" ? false : requireVerified,
        logo_url: logoUrl,
        brand_color: brandColor,
        session_ttl_seconds:
          preset === "service" || !ttlEnabled ? 0 : durationSeconds(ttlValue, ttlUnit),
        post_logout_redirect_uris: preset === "service" ? "" : postLogoutUris,
      });
      setModalOpen(false);
      setCreated(result);
      setClientId("");
      setRedirectUris("");
      setTtlEnabled(preset === "website");
      setTtlValue("7");
      setTtlUnit("days");
      setPostLogoutUris("");
      setScope("");
      setLogoUrl("");
      setBrandColor("");
      load();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Something went wrong");
    } finally {
      setSubmitting(false);
    }
  };

  // Setting changes return the updated application, so the list is patched
  // in place instead of fetched again.
  const replaceClient = (updated: Client) =>
    setClients((prev) => prev?.map((c) => (c.client_id === updated.client_id ? { ...c, ...updated } : c)) ?? prev);

  const toggleEnabled = async (client: Client) => {
    replaceClient(await api.post<Client>(`/clients/${client.client_id}/toggle-enabled`));
    show(client.enabled ? `${displayName(client)} disabled` : `${displayName(client)} re-enabled`);
  };

  const toggleSignup = async (client: Client) => {
    replaceClient(await api.post<Client>(`/clients/${client.client_id}/toggle-signup`));
    show(client.allow_signup ? `Signup turned off for ${displayName(client)}` : `Signup turned on for ${displayName(client)}`);
  };

  const deleteClient = async (client: Client) => {
    await api.delete(`/clients/${client.client_id}`);
    show(`${displayName(client)} deleted`);
    setManaging(null);
    load();
  };

  return (
    <>
      <div className={group ? "section-head" : "header"}>
        {group ? (
          <div>
            <h2 className="panel__title">Applications</h2>
            <p className="subtitle">Each has its own client ID; websites and servers also get their own secret.</p>
          </div>
        ) : (
          <div>
            <h1 className="title">Applications</h1>
            <p className="subtitle">Everything people sign in to, in every group.</p>
          </div>
        )}
        <div style={{ display: "flex", gap: 10 }}>
          <button
            type="button"
            className="btn btn--secondary"
            onClick={() => {
              setGuideClient(clients && clients.length > 0 ? clients[0] : null);
              setGuideOpen(true);
            }}
          >
            Integration Guide
          </button>
          <button type="button" className="btn btn--primary" onClick={() => setModalOpen(true)}>
            <PlusIcon width={16} height={16} /> Add application
          </button>
        </div>
      </div>

      {mine && mine.length > 0 && (
        <input
          type="search"
          placeholder="Search by name or client ID…"
          value={search}
          onChange={(e) => setSearch(e.target.value)}
          style={{ maxWidth: 320, marginBottom: 16, display: "block" }}
        />
      )}

      {mine?.length === 0 ? (
        <EmptyState
          icon={<AppsIcon width={20} height={20} />}
          title="No applications yet"
          description="Add the first website, mobile app, or AI assistant that should let people log in."
          action={
            <button type="button" className="btn btn--primary" onClick={() => setModalOpen(true)}>
              <PlusIcon width={16} height={16} /> Add application
            </button>
          }
        />
      ) : (
        <div className="table-wrap">
          <table className="table table--clickable">
            <thead>
              <tr>
                <th>Application</th>
                <th>Type</th>
                {!group && <th>Group</th>}
                <th>Status</th>
                <th>Signup</th>
                <th></th>
              </tr>
            </thead>
            <tbody>
              {filtered?.length === 0 && (
                <tr>
                  <td colSpan={group ? 5 : 6}>No applications match "{search}".</td>
                </tr>
              )}
              {filtered?.map((c) => (
                <ClientRow
                  key={c.id}
                  client={c}
                  showGroup={!group}
                  onManage={() => setManaging(c)}
                  onToggleSignup={() => toggleSignup(c)}
                  onDisable={() =>
                    confirm({
                      title: `${c.enabled ? "Disable" : "Re-enable"} ${displayName(c)}?`,
                      description: c.enabled
                        ? "This immediately blocks anyone from logging in or refreshing a token with this application, without deleting it or losing its history. You can re-enable it any time."
                        : "This lets the application accept logins and token refreshes again.",
                      danger: c.enabled,
                      confirmLabel: c.enabled ? "Disable" : "Re-enable",
                      onConfirm: () => toggleEnabled(c),
                    })
                  }
                  onDelete={() =>
                    confirm({
                      title: `Remove ${displayName(c)}?`,
                      description:
                        "Permanently removes this application and immediately blocks all logins and token refreshes. This cannot be undone.",
                      danger: true,
                      confirmLabel: "Remove",
                      onConfirm: () => deleteClient(c),
                    })
                  }
                />
              ))}
            </tbody>
          </table>
        </div>
      )}

      {modalOpen && (
        <Modal title="Add an application" wide onClose={() => setModalOpen(false)}>
          {error && <div className="alert alert--error">{error}</div>}
          <form onSubmit={onSubmit} style={{ display: "flex", flexDirection: "column", gap: 20 }}>
            {group ? (
              <p className="group-note">
                Goes in <strong>{group.name}</strong>: everyone in the group can sign in to it with their existing
                account.
              </p>
            ) : (
              <div className="field">
                <label htmlFor="app-group">Group</label>
                <select id="app-group" required value={groupChoice} onChange={(e) => setGroupChoice(e.target.value)}>
                  {(pools ?? []).map((p) => (
                    <option key={p.id} value={p.name}>
                      {p.name}
                    </option>
                  ))}
                  <option value={NEW_GROUP}>New group…</option>
                </select>
                {groupChoice === NEW_GROUP && (
                  <input
                    aria-label="New group name"
                    required
                    placeholder="e.g. MyApp"
                    value={newGroupName}
                    onChange={(e) => setNewGroupName(e.target.value)}
                    style={{ marginTop: 8 }}
                  />
                )}
                <span className="field__hint">
                  Applications in one group share its users: one account signs in to all of them. Put your website,
                  mobile app and anything else for the same product in the same group.
                </span>
              </div>
            )}

            <div className="field">
              <label htmlFor="preset">What are you connecting?</label>
              <select id="preset" value={preset} onChange={(e) => applyPreset(e.target.value as Preset)}>
                {(Object.keys(PRESET_INFO) as Preset[]).map((p) => (
                  <option key={p} value={p}>
                    {PRESET_INFO[p].label}
                  </option>
                ))}
              </select>
              <span className="field__hint">
                {PRESET_INFO[preset].how} You get a client ID{PRESET_INFO[preset].secret ? " and a client secret" : ""}.
              </span>
            </div>


            <div className="field">
              <label htmlFor="client_id">Give it a name</label>
              <input
                id="client_id"
                required
                placeholder="e.g. marketing-site, support-bot, claude-desktop"
                value={clientId}
                onChange={(e) => setClientId(e.target.value)}
              />
              <span className="field__hint">Just an internal label so you can recognize it later.</span>
            </div>

            {preset !== "service" && (
              <div className="field">
                <div style={{ display: "flex", justifyContent: "space-between", alignItems: "baseline" }}>
                  <label htmlFor="redirect_uris">
                    Where should we send people back to after login?
                  </label>
                  {(preset === "mobile" || preset === "assistant") && (
                    <QuickRedirects kind={preset === "mobile" ? "mobile" : "tool"} onAdd={(uri) => setRedirectUris((prev) => appendLine(prev, uri))} />
                  )}
                </div>
                <LinkListInput
                  id="redirect_uris"
                  required
                  placeholder="https://yourapp.com/callback"
                  value={redirectUris}
                  onChange={setRedirectUris}
                />
              </div>
            )}

            {preset !== "service" && (
              <div className="field">
                <label style={{ display: "flex", alignItems: "center", gap: 8, fontSize: 14 }}>
                  <input type="checkbox" checked={allowSignup} onChange={(e) => setAllowSignup(e.target.checked)} />
                  Let people create their own account from this app's login page
                </label>
                <span className="field__hint">
                  On: anyone can sign up themselves (from this app, or any other app in the same
                  group). Off: only you can add users — from Manage on this app, or the
                  Users page.
                </span>
              </div>
            )}

            {preset !== "service" && (
              <div className="field">
                <label style={{ display: "flex", alignItems: "center", gap: 8, fontSize: 14 }}>
                  <input type="checkbox" checked={requireVerified} onChange={(e) => setRequireVerified(e.target.checked)} />
                  Require a verified email before people get in
                </label>
                <span className="field__hint">
                  On: people confirm their email from a link before they can use the app. Off: they get
                  in straight away.
                </span>
              </div>
            )}

            {preset !== "service" && (
              <>
                <SessionTimeoutField
                  enabled={ttlEnabled}
                  value={ttlValue}
                  unit={ttlUnit}
                  onChange={(on, v, u) => {
                    setTtlEnabled(on);
                    setTtlValue(v);
                    setTtlUnit(u);
                  }}
                />
                <PostLogoutUrisField value={postLogoutUris} onChange={setPostLogoutUris} />
              </>
            )}

            <details>
              <summary style={{ cursor: "pointer", fontSize: 13, fontWeight: 600, color: "var(--text-muted)" }}>
                Advanced settings (rarely needed)
              </summary>
              <div style={{ marginTop: 14 }}>
                <div className="field">
                  <label htmlFor="client_type">Can this app keep a secret safely?</label>
                  <select id="client_type" value={clientType} onChange={(e) => setClientType(e.target.value)}>
                    <option value="public">No — it's public (browser, mobile app, or AI assistant)</option>
                    <option value="confidential">Yes — it runs on my own server</option>
                  </select>
                </div>
                <div className="field">
                  <label>What is it allowed to do</label>
                  <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
                    {Object.entries(GRANT_LABELS).map(([g, label]) => (
                      <label key={g} style={{ display: "flex", alignItems: "center", gap: 8, fontSize: 14 }}>
                        <input type="checkbox" checked={grants.includes(g)} onChange={() => toggleGrant(g)} />
                        {label}
                      </label>
                    ))}
                  </div>
                </div>
                <div className="field">
                  <label htmlFor="scope">
                    Allowed scopes <span className="field__hint">(space-separated — leave blank for the default access level)</span>
                  </label>
                  <input id="scope" placeholder="openid profile email" value={scope} onChange={(e) => setScope(e.target.value)} />
                </div>
                <div className="field">
                  <label htmlFor="logo_url">
                    Logo URL <span className="field__hint">(optional — shown on this app's login/signup/consent pages)</span>
                  </label>
                  <input
                    id="logo_url"
                    placeholder="https://yourapp.com/logo.png"
                    value={logoUrl}
                    onChange={(e) => setLogoUrl(e.target.value)}
                  />
                </div>
                <div className="field">
                  <label htmlFor="brand_color">
                    Brand color <span className="field__hint">(optional — CSS color, e.g. #1d4ed8)</span>
                  </label>
                  <input
                    id="brand_color"
                    placeholder="#1d4ed8"
                    value={brandColor}
                    onChange={(e) => setBrandColor(e.target.value)}
                  />
                </div>
              </div>
            </details>

            <button type="submit" className="btn btn--primary btn--block" disabled={submitting}>
              Add application
            </button>
          </form>
        </Modal>
      )}

      {created && (
        <Modal title="Application created" wide onClose={() => setCreated(null)}>
          <p className="field__hint" style={{ marginTop: -8 }}>
            <strong>{created.client_name || created.client_id}</strong> was added.
          </p>
          <Credentials client={created} secret={created.client_secret} />
          <div style={{ display: "flex", gap: 10, marginTop: 16 }}>
            <button
              type="button"
              className="btn btn--primary"
              style={{ flex: 1 }}
              onClick={() => {
                const c = created;
                setCreated(null);
                setGuideClient(c);
                setGuideOpen(true);
              }}
            >
              View Integration Guide & Code
            </button>
            <button type="button" className="btn btn--secondary" onClick={() => setCreated(null)}>
              Done
            </button>
          </div>
        </Modal>
      )}

      {managing && (
        <ManageApplication
          client={managing}
          allClients={clients ?? []}
          onClose={() => setManaging(null)}
          onUpdated={replaceClient}
          onChanged={load}
          onToggleEnabled={() => toggleEnabled(managing)}
          onDelete={() => deleteClient(managing)}
        />
      )}

      {guideOpen && (
        <IntegrationModal
          client={guideClient}
          allClients={clients ?? []}
          clientSecret={guideClient?.client_secret}
          onSelectClient={(c) => setGuideClient(c)}
          appOnly
          onClose={() => {
            setGuideOpen(false);
            setGuideClient(null);
          }}
        />
      )}

      {dialog}
    </>
  );
}

function kindOf(client: Client): string {
  if (!client.grant_types.includes("authorization_code")) return "Service";
  return client.client_type === "confidential" ? "Website" : "App or AI assistant";
}

function ClientRow({
  client,
  showGroup,
  onManage,
  onToggleSignup,
  onDisable,
  onDelete,
}: {
  client: Client;
  showGroup: boolean;
  onManage: () => void;
  onToggleSignup: () => void;
  onDisable: () => void;
  onDelete: () => void;
}) {
  return (
    <tr
      style={{ opacity: client.enabled ? 1 : 0.55 }}
      tabIndex={0}
      onClick={(e) => {
        // Clicks on the row's own controls (copy, switch, menu) stay theirs.
        if (!(e.target as HTMLElement).closest("button, a, input, label, [role=menu]")) onManage();
      }}
      onKeyDown={(e) => {
        if (e.key === "Enter" && e.target === e.currentTarget) onManage();
      }}
    >
      <td>
        {client.client_name && <div style={{ fontWeight: 600 }}>{client.client_name}</div>}
        <CopyableId value={client.client_id} max={32} />
      </td>
      <td style={{ color: "var(--text-muted)" }}>{kindOf(client)}</td>
      {showGroup && (
        <td>
          {client.pool_name ? (
            <Link to={`/admin/groups/${encodeURIComponent(client.pool_name)}`} className="table-link">
              {client.pool_name}
            </Link>
          ) : (
            <span style={{ color: "var(--text-muted)" }} title="Registered itself, e.g. an AI assistant">
              Self-registered
            </span>
          )}
        </td>
      )}
      <td>
        <Badge variant={client.enabled ? "success" : "neutral"}>{client.enabled ? "Active" : "Disabled"}</Badge>
      </td>
      <td>
        {client.registration_method === "cimd" || !client.grant_types.includes("authorization_code") ? (
          <span style={{ color: "var(--text-muted)" }}>—</span>
        ) : (
          <label className="signup-cell">
            <Switch
              label={`Let people sign up to ${displayName(client)}`}
              checked={client.allow_signup}
              onChange={onToggleSignup}
            />
            <span>{client.allow_signup ? "Open" : "Admins only"}</span>
          </label>
        )}
      </td>
      <td>
        <div className="row-actions">
          <button type="button" className="btn btn--secondary" onClick={onManage}>
            Manage
          </button>
          <Menu
            items={[
              { label: client.enabled ? "Disable" : "Re-enable", onSelect: onDisable, danger: client.enabled },
              { label: "Remove…", onSelect: onDelete, danger: true },
            ]}
          />
        </div>
      </td>
    </tr>
  );
}
