import { FormEvent, useEffect, useMemo, useState } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import { Modal } from "../components/Modal";
import { Switch } from "../components/Switch";
import { EmptyState } from "../components/EmptyState";
import { useConfirmDialog } from "../components/ConfirmDialog";
import { useToast } from "../components/ToastProvider";
import { ChevronIcon, GroupsIcon, PlusIcon } from "../components/Icons";
import { api, ApiError, Client, Pool } from "../api";
import { Applications } from "./Applications";

const groupPath = (name: string) => `/admin/groups/${encodeURIComponent(name)}`;
const appName = (c: Client) => c.client_name || c.client_id;

function kindOf(c: Client): string {
  if (!c.grant_types.includes("authorization_code")) return "Server";
  if (c.application_type === "native") return "Mobile / app";
  return c.client_type === "confidential" ? "Website" : "Browser app";
}

/** Every group, each with the applications inside it. */
export function Groups() {
  const [pools, setPools] = useState<Pool[] | null>(null);
  const [clients, setClients] = useState<Client[] | null>(null);
  const [createOpen, setCreateOpen] = useState(false);
  const navigate = useNavigate();

  useEffect(() => {
    api.get<Pool[]>("/pools").then(setPools);
    api.get<Client[]>("/clients").then(setClients);
  }, []);

  const appsByGroup = useMemo(() => {
    const map = new Map<string, Client[]>();
    for (const c of clients ?? []) if (c.pool_name) map.set(c.pool_name, [...(map.get(c.pool_name) ?? []), c]);
    return map;
  }, [clients]);
  const selfRegistered = (clients ?? []).filter((c) => !c.pool_name);

  return (
    <>
      <div className="header">
        <div>
          <h1 className="title">Groups</h1>
          <p className="subtitle">A group is one product: its users, and every application they sign in to.</p>
        </div>
        <button type="button" className="btn btn--primary" onClick={() => setCreateOpen(true)}>
          <PlusIcon width={16} height={16} /> Create group
        </button>
      </div>

      <ol className="steps">
        <li>
          <strong>Create a group</strong>
          <span>One per product, e.g. “MyApp”.</span>
        </li>
        <li>
          <strong>Add its applications</strong>
          <span>Your website, mobile app and server, each with its own client ID.</span>
        </li>
        <li>
          <strong>One account everywhere</strong>
          <span>People sign up once and sign in to every application in the group.</span>
        </li>
      </ol>

      {pools === null || clients === null ? null : pools.length === 0 ? (
        <EmptyState
          icon={<GroupsIcon width={20} height={20} />}
          title="No groups yet"
          description="Create a group for your product, then add its website, mobile app and server to it."
          action={
            <button type="button" className="btn btn--primary" onClick={() => setCreateOpen(true)}>
              <PlusIcon width={16} height={16} /> Create group
            </button>
          }
        />
      ) : (
        <div className="group-grid">
          {pools.map((pool) => {
            const apps = appsByGroup.get(pool.name) ?? [];
            const people = pool.user_count ?? 0;
            return (
              <Link key={pool.id} to={groupPath(pool.name)} className="group-tile">
                <div className="group-tile__head">
                  <span className="group-tile__name">{pool.name}</span>
                  <ChevronIcon width={16} height={16} className="group-tile__go" />
                </div>
                <div className="group-tile__meta">
                  {apps.length} application{apps.length === 1 ? "" : "s"} · {people.toLocaleString()}{" "}
                  {people === 1 ? "person" : "people"}
                </div>
                {apps.length === 0 ? (
                  <div className="group-tile__empty">No applications yet</div>
                ) : (
                  <ul className="group-tile__apps">
                    {apps.slice(0, 4).map((c) => (
                      <li key={c.id}>
                        <span className="group-tile__app">{appName(c)}</span>
                        <span className="group-tile__kind">{kindOf(c)}</span>
                      </li>
                    ))}
                    {apps.length > 4 && <li className="group-tile__more">+{apps.length - 4} more</li>}
                  </ul>
                )}
              </Link>
            );
          })}
        </div>
      )}

      {selfRegistered.length > 0 && (
        <p className="field__hint" style={{ marginTop: 20 }}>
          {selfRegistered.length} self-registered client{selfRegistered.length === 1 ? "" : "s"} (AI assistants and
          tools that registered themselves) {selfRegistered.length === 1 ? "isn't" : "aren't"} in a group; see{" "}
          <Link to="/admin/clients" className="table-link">
            Applications
          </Link>
          .
        </p>
      )}

      {createOpen && (
        <CreateGroupModal
          onClose={() => setCreateOpen(false)}
          onCreated={(name) => navigate(groupPath(name))}
        />
      )}
    </>
  );
}

/** One group: what it is, its applications, and its settings. */
export function GroupPage() {
  const { name = "" } = useParams();
  const [pool, setPool] = useState<Pool | null | undefined>(undefined);
  const [clients, setClients] = useState<Client[]>([]);
  const [moveOpen, setMoveOpen] = useState(false);
  const { confirm, dialog } = useConfirmDialog();
  const { show } = useToast();
  const navigate = useNavigate();

  const load = async () => {
    const [pools, all] = await Promise.all([api.get<Pool[]>("/pools"), api.get<Client[]>("/clients")]);
    setPool(pools.find((p) => p.name === name) ?? null);
    setClients(all);
  };

  useEffect(() => {
    setPool(undefined);
    load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [name]);

  if (pool === undefined) return null;
  if (pool === null) {
    return (
      <EmptyState
        icon={<GroupsIcon width={20} height={20} />}
        title="This group doesn't exist"
        description="It may have been deleted or renamed."
        action={
          <Link to="/admin/groups" className="btn btn--secondary">
            All groups
          </Link>
        }
      />
    );
  }

  const apps = clients.filter((c) => c.pool_name === pool.name);
  const elsewhere = clients.filter((c) => c.pool_name && c.pool_name !== pool.name);
  const people = pool.user_count ?? 0;

  const deleteGroup = () =>
    confirm({
      title: `Delete ${pool.name}?`,
      description: "The group has no applications, so no one's account is affected.",
      danger: true,
      confirmLabel: "Delete group",
      onConfirm: async () => {
        await api.delete(`/pools/${encodeURIComponent(pool.name)}`);
        show(`${pool.name} deleted`);
        navigate("/admin/groups");
      },
    });

  return (
    <>
      <nav className="crumbs" aria-label="Breadcrumb">
        <Link to="/admin/groups">Groups</Link>
        <span aria-hidden="true">/</span>
        <span>{pool.name}</span>
      </nav>

      <div className="header">
        <div>
          <h1 className="title">{pool.name}</h1>
          <p className="subtitle">
            One account works in every application below. Tokens they get for your API all carry the same user ID
            (<code>sub</code>).
          </p>
        </div>
        <Link className="btn btn--secondary" to={`/admin/users?${new URLSearchParams({ pool: pool.name })}`}>
          {people.toLocaleString()} {people === 1 ? "person" : "people"}
        </Link>
      </div>

      <section className="panel">
        <Applications group={pool} key={pool.name} />
      </section>

      <section className="panel" style={{ marginTop: 16 }}>
        <h2 className="panel__title">Settings</h2>
        <div className="setting-row">
          <span className="setting-row__text">
            <strong>New applications start locked</strong>
            <span>No one can sign in to a new application until you choose people or teams for it.</span>
          </span>
          <Switch
            label="New applications start locked"
            checked={!!pool.restrict_new_apps}
            onChange={async () => {
              try {
                const updated = await api.post<Pool>(`/pools/${encodeURIComponent(pool.name)}/toggle-restrict-new-apps`);
                setPool({ ...pool, ...updated });
              } catch (err) {
                show(err instanceof ApiError ? err.message : "Couldn't change that", "error");
              }
            }}
          />
        </div>
        <div className="setting-row">
          <span className="setting-row__text">
            <strong>Move an application here</strong>
            <span>
              Its users join this group. People in its old group can no longer sign in to it and are signed out of it.
            </span>
          </span>
          <button type="button" className="btn btn--secondary" onClick={() => setMoveOpen(true)} disabled={elsewhere.length === 0}>
            Move application…
          </button>
        </div>
        <div className="setting-row">
          <span className="setting-row__text">
            <strong>Delete group</strong>
            <span>
              {apps.length
                ? "Move or remove its applications first. A group with applications can't be deleted."
                : "The group has no applications."}
            </span>
          </span>
          <button type="button" className="btn btn--danger" onClick={deleteGroup} disabled={apps.length > 0}>
            Delete group
          </button>
        </div>
      </section>

      {moveOpen && (
        <MoveAppModal
          pool={pool}
          candidates={elsewhere}
          onClose={() => setMoveOpen(false)}
          onMoved={async (label) => {
            setMoveOpen(false);
            show(`${label} moved to ${pool.name}`);
            await load();
          }}
        />
      )}
      {dialog}
    </>
  );
}

function CreateGroupModal({ onClose, onCreated }: { onClose: () => void; onCreated: (name: string) => void }) {
  const [name, setName] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);

  const onSubmit = async (e: FormEvent) => {
    e.preventDefault();
    setSubmitting(true);
    setError(null);
    try {
      await api.post("/pools", { name: name.trim() });
      onCreated(name.trim());
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Something went wrong");
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <Modal title="Create a group" onClose={onClose}>
      <p className="modal__lead">Next, you'll add its applications: website, mobile app, server.</p>
      {error && <div className="alert alert--error">{error}</div>}
      <form onSubmit={onSubmit}>
        <div className="field">
          <label htmlFor="group-name">Name</label>
          <input id="group-name" required autoFocus placeholder="e.g. MyApp" value={name} onChange={(e) => setName(e.target.value)} />
          <span className="field__hint">Usually your product's name. Only admins see it.</span>
        </div>
        <button type="submit" className="btn btn--primary btn--block" disabled={submitting}>
          Create group
        </button>
      </form>
    </Modal>
  );
}

function MoveAppModal({
  pool,
  candidates,
  onClose,
  onMoved,
}: {
  pool: Pool;
  candidates: Client[];
  onClose: () => void;
  onMoved: (label: string) => void;
}) {
  const [selected, setSelected] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);

  const onSubmit = async (e: FormEvent) => {
    e.preventDefault();
    setError(null);
    setSubmitting(true);
    try {
      await api.post(`/pools/${encodeURIComponent(pool.name)}/assign-client`, { client_id: selected });
      const chosen = candidates.find((c) => c.client_id === selected);
      onMoved(chosen ? appName(chosen) : selected);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Something went wrong");
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <Modal title={`Move an application to ${pool.name}`} onClose={onClose}>
      <p className="modal__lead">
        Its users join <strong>{pool.name}</strong>. If someone has an account with the same email in both, you'll be
        asked to sort that out first.
      </p>
      {error && <div className="alert alert--error">{error}</div>}
      <form onSubmit={onSubmit}>
        <div className="field">
          <label htmlFor="move-app">Application</label>
          <select id="move-app" required value={selected} onChange={(e) => setSelected(e.target.value)}>
            <option value="">Choose an application…</option>
            {candidates.map((c) => (
              <option key={c.id} value={c.client_id}>
                {appName(c)} (now in {c.pool_name})
              </option>
            ))}
          </select>
        </div>
        <button type="submit" className="btn btn--primary btn--block" disabled={submitting || !selected}>
          Move here
        </button>
      </form>
    </Modal>
  );
}
