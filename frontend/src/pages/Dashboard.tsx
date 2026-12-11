import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { api, AttentionItem, AuditEvent, DashboardData, HeldEmailLink } from "../api";
import { LiveIndicator, useDebounced, useLiveEvents } from "../live";
import { ActivityList } from "../components/ActivityList";
import { DailyChart, OutcomeTotals } from "../components/charts";
import { useToast } from "../components/ToastProvider";
import { AppsIcon, ChevronIcon, GroupsIcon, MailIcon, ResourcesIcon, UsersIcon } from "../components/Icons";

const STAT_META = {
  clients: { label: "Applications", hint: "Websites, apps and AI assistants people sign in to", icon: AppsIcon, accent: "#4f46e5", soft: "rgba(79, 70, 229, 0.1)", to: "/admin/clients" },
  users: { label: "Users", hint: "Everyone who can sign in", icon: UsersIcon, accent: "#16a34a", soft: "rgba(22, 163, 74, 0.1)", to: "/admin/users" },
  pools: { label: "Groups", hint: "Products: their users and applications", icon: GroupsIcon, accent: "#d97706", soft: "rgba(217, 119, 6, 0.1)", to: "/admin/groups" },
  resources: { label: "APIs & MCP servers", hint: "What access tokens are issued for", icon: ResourcesIcon, accent: "#0891b2", soft: "rgba(8, 145, 178, 0.1)", to: "/admin/resources" },
};

const KIND_LABELS: Record<HeldEmailLink["kind"], string> = {
  password_reset: "Password reset",
  email_verification: "Email verification",
  account_deletion: "Account deletion",
};

// Events after which the list of unsent email links may have changed.
const LINK_EVENTS = new Set(["email_link_held", "email_verified", "password_reset_completed"]);

// Events that change one of the counts at the top.
const changesCounts = (event: string) =>
  event === "signup_success" || /^(client|pool|resource|user)_(created|registered|deleted)$/.test(event);

/** Counts a live event into the last-7-days numbers. */
function addToWeek(week: DashboardData["week"], e: AuditEvent): DashboardData["week"] {
  const day = Math.floor(e.ts / 86400) * 86400;
  const series = week.series.some((d) => d.day === day)
    ? week.series
    : [...week.series.slice(1), { day, success: 0, warning: 0, error: 0 }];
  return {
    totals: { ...week.totals, [e.outcome]: week.totals[e.outcome] + 1 },
    series: series.map((d) => (d.day === day ? { ...d, [e.outcome]: d[e.outcome] + 1 } : d)),
  };
}

function expiresIn(expires: number): string {
  const minutes = Math.max(0, Math.round((expires * 1000 - Date.now()) / 60000));
  if (minutes < 60) return `${minutes} min`;
  const hours = Math.round(minutes / 60);
  return `${hours} hour${hours === 1 ? "" : "s"}`;
}

export function Dashboard() {
  const [data, setData] = useState<DashboardData | null>(null);

  // Everything on this page comes from one request...
  const load = () => api.get<DashboardData>("/dashboard").then(setData);
  useEffect(() => {
    load();
  }, []);

  // ...and then stays current as things happen, without a refresh.
  const reloadSoon = useDebounced(() => load(), 800);
  useLiveEvents((m) => {
    if (m === "resync") return void load();
    if (changesCounts(m.event)) return void reloadSoon();
    setData((d) => d && { ...d, recent: [m, ...d.recent.filter((e) => e.id !== m.id)].slice(0, 8), week: addToWeek(d.week, m) });
    if (LINK_EVENTS.has(m.event)) {
      api.get<DashboardData["email_links"]>("/email-links").then((links) => setData((d) => d && { ...d, email_links: links }));
    }
  });

  if (!data) return null;

  const { current, previous } = data.pulse;

  return (
    <>
      <div className="header">
        <div>
          <h1 className="title">Overview</h1>
          <p className="subtitle">How sign-ins are going across your applications over the last 7 days.</p>
        </div>
        <LiveIndicator />
      </div>

      {data.email_links.links.length > 0 && (
        <HeldLinks
          smtpConfigured={data.email_links.smtp_configured}
          links={data.email_links.links}
          onDismissed={(id) =>
            setData((d) => d && { ...d, email_links: { ...d.email_links, links: d.email_links.links.filter((l) => l.id !== id) } })
          }
        />
      )}

      <div className="kpis">
        <Kpi label="Sign-ins" hint="Successful sign-ins, with a password or a passkey" value={current.sign_ins} before={previous.sign_ins} />
        <Kpi label="People signed in" hint="Different people who signed in at least once" value={current.people} before={previous.people} />
        <Kpi label="New sign-ups" hint="Accounts people created themselves" value={current.sign_ups} before={previous.sign_ups} />
        <Kpi label="Failed sign-ins" hint="Wrong password or code; lower is better" value={current.failed} before={previous.failed} lowerIsBetter />
      </div>

      {data.counts.clients === 0 && (
        <section className="panel panel--onboarding">
          <div>
            <h2 className="panel__title">Connect your first application</h2>
            <p className="panel__hint">
              Add the website, app or AI assistant that should let people log in, and get ready-to-copy code.
            </p>
          </div>
          <div style={{ display: "flex", gap: 10, flexWrap: "wrap" }}>
            <Link to="/admin/resources" className="btn btn--secondary">
              Register an API or MCP server
            </Link>
            <Link to="/admin/clients" className="btn btn--primary">
              Add an application
            </Link>
          </div>
        </section>
      )}

      <div className="overview-grid">
        <section className="panel overview-grid__wide">
          <div className="panel__head">
            <div>
              <h2 className="panel__title">Activity</h2>
              <p className="panel__hint">Every sign-in, token and change, per day and by outcome.</p>
            </div>
            <Link to="/admin/analytics" className="panel__link">
              Analytics
            </Link>
          </div>
          <OutcomeTotals totals={data.week.totals} />
          <DailyChart series={data.week.series} height={170} label="Events per day over the last 7 days, by outcome" />
        </section>

        <section className="panel">
          <div className="panel__head">
            <div>
              <h2 className="panel__title">Needs attention</h2>
              <p className="panel__hint">Security and setup, most pressing first.</p>
            </div>
          </div>
          <Attention items={data.attention} />
        </section>

        <section className="panel overview-grid__wide">
          <div className="panel__head">
            <h2 className="panel__title">Recent activity</h2>
            <Link to="/admin/audit" className="panel__link">
              Activity log
            </Link>
          </div>
          {data.recent.length === 0 ? (
            <p className="chart-empty">Nothing yet. Sign-ins and changes will show up here.</p>
          ) : (
            <ActivityList events={data.recent} compact />
          )}
        </section>

        <section className="panel">
          <div className="panel__head">
            <div>
              <h2 className="panel__title">Your setup</h2>
              <p className="panel__hint">What this server manages.</p>
            </div>
          </div>
          <ul className="inventory">
            {(["clients", "users", "pools", "resources"] as const).map((key) => {
              const meta = STAT_META[key];
              return (
                <li key={key}>
                  <Link to={meta.to} className="inventory__row">
                    <span className="inventory__icon" style={{ color: meta.accent, background: meta.soft }}>
                      <meta.icon width={15} height={15} />
                    </span>
                    <span className="inventory__text">
                      <span className="inventory__label">{meta.label}</span>
                      <span className="inventory__hint">{meta.hint}</span>
                    </span>
                    <span className="inventory__value">{data.counts[key]}</span>
                  </Link>
                </li>
              );
            })}
          </ul>
        </section>
      </div>
    </>
  );
}

function Kpi({
  label,
  hint,
  value,
  before,
  lowerIsBetter = false,
}: {
  label: string;
  hint: string;
  value: number;
  before: number;
  lowerIsBetter?: boolean;
}) {
  const diff = value - before;
  const pct = before ? Math.round((Math.abs(diff) / before) * 100) : null;
  const good = diff === 0 ? null : (diff > 0) !== lowerIsBetter;
  return (
    <div className="kpi" title={hint}>
      <span className="kpi__label">{label}</span>
      <span className="kpi__value">{value.toLocaleString()}</span>
      <span className="kpi__foot">
        {diff === 0 ? (
          <span className="kpi__delta">Same as the week before</span>
        ) : (
          <span className={`kpi__delta ${good ? "is-good" : "is-bad"}`}>
            {diff > 0 ? "▲" : "▼"} {pct === null ? `${Math.abs(diff)} more` : `${pct}%`}
            <span className="kpi__vs"> vs the week before ({before.toLocaleString()})</span>
          </span>
        )}
      </span>
    </div>
  );
}

function Attention({ items }: { items: AttentionItem[] }) {
  if (items.length === 0) {
    return (
      <div className="attention-ok">
        <strong>All clear</strong>
        <span>Nothing needs you right now.</span>
      </div>
    );
  }
  return (
    <ul className="attention">
      {items.map((item, i) => {
        const body = (
          <>
            <span className={`attention__dot attention__dot--${item.level}`} aria-hidden="true" />
            <span className="attention__text">
              <span className="attention__title">{item.title}</span>
              <span className="attention__detail">{item.detail}</span>
            </span>
          </>
        );
        return (
          <li key={i}>
            {item.to ? (
              <Link to={item.to} className="attention__item">
                {body}
                <ChevronIcon width={14} height={14} className="attention__go" />
              </Link>
            ) : (
              <div className="attention__item">{body}</div>
            )}
          </li>
        );
      })}
    </ul>
  );
}

function HeldLinks({
  smtpConfigured,
  links,
  onDismissed,
}: {
  smtpConfigured: boolean;
  links: HeldEmailLink[];
  onDismissed: (id: string) => void;
}) {
  const { show } = useToast();
  // Each link is one short line; its details and actions open below it.
  const [open, setOpen] = useState<string | null>(null);

  const copy = async (link: HeldEmailLink) => {
    try {
      await navigator.clipboard.writeText(link.link);
      show(`Link for ${link.email} copied`);
    } catch {
      show("Couldn't copy -- your browser blocked clipboard access", "error");
    }
  };

  const dismiss = async (link: HeldEmailLink) => {
    await api.delete(`/email-links/${link.id}`);
    onDismissed(link.id);
  };

  // One card per waiting link: what it is, who it's for and its actions on
  // one row; the arrow opens why it's waiting and when it expires.
  return (
    <section className="held-links" aria-label={links.length === 1 ? "1 email couldn't be sent" : `${links.length} emails couldn't be sent`}>
      {links.map((l) => {
        const expanded = open === l.id;
        return (
          <article key={l.id} className={`held-card${expanded ? " is-open" : ""}`}>
            <div className="held-card__row">
              <span className="held-card__icon" aria-hidden="true">
                <MailIcon width={15} height={15} />
              </span>
              <strong className="held-card__kind">{KIND_LABELS[l.kind]}</strong>
              <span className="held-card__email" title={l.email}>
                {l.email}
              </span>
              <button type="button" className="btn btn--secondary" onClick={() => copy(l)}>
                Copy link
              </button>
              <button type="button" className="btn btn--ghost" onClick={() => dismiss(l)}>
                Dismiss
              </button>
              <button
                type="button"
                className="held-card__toggle"
                aria-expanded={expanded}
                aria-controls={`held-${l.id}`}
                aria-label={expanded ? "Hide details" : "Show details"}
                onClick={() => setOpen(expanded ? null : l.id)}
              >
                <ChevronIcon width={16} height={16} />
              </button>
            </div>
            {expanded && (
              <p id={`held-${l.id}`} className="held-card__detail">
                {l.reason === "smtp_failed" || smtpConfigured
                  ? "Sending this email failed"
                  : "Email isn't set up on this server (SMTP_HOST)"}
                , so send this link to {l.email} yourself. Anyone with it can use it until it expires in{" "}
                {expiresIn(l.expires)}.
              </p>
            )}
          </article>
        );
      })}
    </section>
  );
}
