import uuid
from datetime import datetime

from sqlalchemy import (
    Index,
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Integer,
    LargeBinary,
    String,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


DEFAULT_CLIENT_SESSION_TTL_SECONDS = 7 * 24 * 60 * 60


class UserPool(Base):
    """A group of clients that share one set of users.

    Clients in the same pool give their users a single shared identity
    (sign up once, log into any of them). Clients in different pools are
    fully isolated from each other's users, even on this same deployment.
    """

    __tablename__ = "user_pools"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String)
    # On: an app added to this group from the console starts with "Only let
    # people you choose log in" turned on, so nobody gets in by default.
    restrict_new_apps: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        UniqueConstraint("client_id", "email", name="uq_users_client_email"),
        Index(
            "uq_users_client_username",
            "client_id",
            "username",
            unique=True,
            postgresql_where=text("username IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    client_id: Mapped[str] = mapped_column(String, ForeignKey("clients.client_id"), index=True)
    email: Mapped[str] = mapped_column(String, index=True)
    username: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    first_name: Mapped[str | None] = mapped_column(String, nullable=True)
    last_name: Mapped[str | None] = mapped_column(String, nullable=True)
    phone: Mapped[str | None] = mapped_column(String, nullable=True)
    password_hash: Mapped[str] = mapped_column(String)
    mfa_secret: Mapped[str | None] = mapped_column(String, nullable=True)
    # SHA-256 hashes of unused recovery codes, for when the phone is lost.
    mfa_recovery_codes: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
    status: Mapped[str] = mapped_column(String, default="active")
    email_verified: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class Contact(Base):
    """One row per unique email address, across all pools and apps.

    Written on every user creation (admin or self-signup) via upsert so the
    record survives pool/app deletion. Never shown in the per-pool auth UI —
    used for marketing, analytics, and CRM exports.
    """

    __tablename__ = "contacts"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    email: Mapped[str] = mapped_column(String, unique=True, index=True)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    first_pool: Mapped[str | None] = mapped_column(String, nullable=True)
    first_app: Mapped[str | None] = mapped_column(String, nullable=True)


class Client(Base):
    __tablename__ = "clients"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_pool_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("user_pools.id"), index=True, nullable=True)
    client_id: Mapped[str] = mapped_column(String, unique=True, index=True)
    # Human-readable display name -- shown on login/consent screens instead of
    # client_id, which for dcr/cimd clients is an opaque token or a bare URL.
    # Optional: falls back to client_id wherever it's rendered.
    client_name: Mapped[str | None] = mapped_column(String, nullable=True)
    client_secret_hash: Mapped[str | None] = mapped_column(String, nullable=True)
    # The secret this one replaced, still accepted until the time below so
    # services can switch over without an outage (see the admin console's
    # "Generate a new secret"). Both None when there is no overlap.
    previous_secret_hash: Mapped[str | None] = mapped_column(String, nullable=True)
    previous_secret_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    client_type: Mapped[str] = mapped_column(String)  # public | confidential
    redirect_uris: Mapped[list[str]] = mapped_column(JSON, default=list)
    grant_types: Mapped[list[str]] = mapped_column(JSON, default=list)
    allowed_scope: Mapped[str] = mapped_column(String, default="")
    registration_method: Mapped[str] = mapped_column(String, default="static")  # static | dcr | cimd
    application_type: Mapped[str] = mapped_column(String, default="web")  # web | native | service
    allow_signup: Mapped[bool] = mapped_column(Boolean, default=True)
    mtls_cert_thumbprint: Mapped[str | None] = mapped_column(String, nullable=True)
    cimd_fetched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    # Optional branding applied to this client's login/signup/consent pages --
    # lets a site's popup/embedded sign-in feel like their own even though
    # the actual form is still served (and the password still only ever
    # touched) by this service. Neither is validated beyond basic shape;
    # logo_url is rendered as an <img src>, brand_color as a CSS color value.
    logo_url: Mapped[str | None] = mapped_column(String, nullable=True)
    brand_color: Mapped[str | None] = mapped_column(String, nullable=True)
    # Off (default): every user in this client's login group can log into
    # it -- today's behavior, unchanged. On: only users with a matching
    # ClientAccessGrant row may, even though they're still in the same
    # group (same shared identity/password) as everyone else. This is the
    # identity-vs-authorization split real IdPs call "app assignment"
    # (Okta's per-app user assignment, Entra ID's "assignment required").
    restrict_access: Mapped[bool] = mapped_column(Boolean, default=False)
    # Off (default) everywhere, set per application: this service only
    # defines roles and reports them (see ClientRole / UserRoleAssignment,
    # and the "roles" claim added to /userinfo) -- it never enforces what a
    # role can do. That's deliberately left to the application itself.
    roles_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    # Off (default): new self-signups get no role, an admin assigns one
    # later. On: the signup page itself offers a role picker from this
    # client's defined roles. Meaningless unless roles_enabled and
    # allow_signup are both also on.
    allow_signup_role_selection: Mapped[bool] = mapped_column(Boolean, default=False)
    # On: people must confirm their email before they get into this app --
    # after signing up, logging in, or with an existing session they see a
    # "check your email" page instead (see _continue_flow). Off for
    # self-registered clients and for apps that existed before the setting;
    # the admin console turns it on for every app added there.
    require_verified_email: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    # On: nobody gets into this app without two-step sign-in (a TOTP code).
    # Someone who hasn't set it up is walked through it right after typing
    # their password -- never on the strength of a session cookie alone, so
    # a stolen session can't add the thief's own authenticator.
    require_mfa: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    # How long a sign-in counts for this application, measured from the
    # moment the user last actually authenticated. Past it, /authorize asks
    # for credentials again and refresh tokens stop working. 0 (the default,
    # and what every self-registered API/MCP client gets) means no
    # per-application limit: only the deployment-wide session and
    # refresh-token lifetimes apply. The admin console turns it on for
    # websites, at DEFAULT_CLIENT_SESSION_TTL_SECONDS.
    session_ttl_seconds: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # This app's own access-token and refresh-token lifetimes; 0 = the
    # deployment-wide ACCESS_TOKEN_TTL_SECONDS / REFRESH_TOKEN_TTL_SECONDS.
    # Only ever shorter than those (see app/oidc/tokens.py's app_ttl): how
    # long a logout or revocation is remembered is sized to the
    # deployment-wide values, so a longer token could outlive it.
    access_token_ttl_seconds: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    refresh_token_ttl_seconds: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # Where /logout may send the browser back to for this application.
    post_logout_redirect_uris: Mapped[list[str]] = mapped_column(JSON, default=list, server_default="[]")
    # Web origins (scheme://host[:port]) allowed to embed this application's
    # sign-in inside their own pages (Auth Elements, see app/oidc/embed.py).
    # Empty = embedding is off; only an admin can set it.
    embed_origins: Mapped[list[str]] = mapped_column(JSON, default=list, server_default="[]")
    # Name of the claim that carries this app's roles in its access and ID
    # tokens -- "roles" unless the app's framework expects another name.
    roles_claim: Mapped[str] = mapped_column(String, default="roles", server_default="roles")
    # OIDC Back-Channel Logout: where this app's server is told, directly,
    # that one of its users has been signed out of it (by themselves, by an
    # admin, or by losing access). Only this app is told -- the others in
    # its login group stay signed in.
    backchannel_logout_uri: Mapped[str | None] = mapped_column(String, nullable=True)
    # New signups through this app join this team automatically.
    signup_team_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("teams.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AdminUser(Base):
    """An operator of this deployment, managed separately from end users --
    logs into /admin to configure pools, clients, resources, and users.
    """

    __tablename__ = "admin_users"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    email: Mapped[str] = mapped_column(String, unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String)
    must_change_password: Mapped[bool] = mapped_column(Boolean, default=False)
    # Two-step sign-in for the console (TOTP), and its unused recovery codes.
    mfa_secret: Mapped[str | None] = mapped_column(String, nullable=True)
    mfa_recovery_codes: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Resource(Base):
    __tablename__ = "resources"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    resource_id: Mapped[str] = mapped_column(String, unique=True, index=True)
    name: Mapped[str] = mapped_column(String)
    metadata_url: Mapped[str | None] = mapped_column(String, nullable=True)
    # Off (disabled): /token refuses to mint any access token audience-bound
    # to this resource, for every client -- see app/oidc/token.py. Clients
    # requesting a `resource` that was never registered here at all are
    # unaffected either way; this only gates resources an admin explicitly
    # catalogued and then explicitly turned off.
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    # On: anyone signing in to get a token for this API or MCP server must
    # have a verified email first, whichever application they come through --
    # including the self-registered ones AI clients create as they connect.
    # See _continue_flow. Off for resources that existed before the setting.
    require_verified_email: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))


class Consent(Base):
    __tablename__ = "consents"
    # Looked up by (user, client) on every authorization.
    __table_args__ = (Index("ix_consents_user_client", "user_id", "client_id"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    client_id: Mapped[str] = mapped_column(String, ForeignKey("clients.client_id"))
    scopes: Mapped[list[str]] = mapped_column(JSON, default=list)
    granted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ClientAccessGrant(Base):
    """Who may log into a `restrict_access` client -- the per-app allow-list
    layered on top of a shared login group, same idea as Okta/Entra ID "app
    assignment". Irrelevant for a client with restrict_access=False, where
    anyone in the group can log in without needing a row here.
    """

    __tablename__ = "client_access_grants"
    __table_args__ = (UniqueConstraint("client_id", "user_id", name="uq_client_access_grants_client_user"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    client_id: Mapped[str] = mapped_column(String, ForeignKey("clients.client_id"), index=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    # Access ends by itself at this time (e.g. a contractor); None = no end.
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ClientRole(Base):
    """A role name an admin defines for one application -- just the string
    itself, no separate id; (client_id, name) together are the identity.
    This service only stores and reports these (see UserRoleAssignment and
    /userinfo's "roles" claim) -- what each role is allowed to do is
    entirely up to that application, not something enforced here.
    """

    __tablename__ = "client_roles"

    client_id: Mapped[str] = mapped_column(String, ForeignKey("clients.client_id"), primary_key=True)
    name: Mapped[str] = mapped_column(String, primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ClientRoleInclude(Base):
    """A composite role: holding `role` also gives `includes` (on the same
    app). Followed through several levels, so "admin" can include "editor",
    which includes "viewer"."""

    __tablename__ = "client_role_includes"
    __table_args__ = (
        ForeignKeyConstraint(["client_id", "role"], ["client_roles.client_id", "client_roles.name"]),
        ForeignKeyConstraint(["client_id", "includes"], ["client_roles.client_id", "client_roles.name"]),
    )

    client_id: Mapped[str] = mapped_column(String, primary_key=True)
    role: Mapped[str] = mapped_column(String, primary_key=True)
    includes: Mapped[str] = mapped_column(String, primary_key=True)


class UserRoleAssignment(Base):
    """One user holding one role (by name) on one client -- a user can hold
    several roles on the same client at once. (client_id, role) must be a
    role that client has defined (see ClientRole).
    """

    __tablename__ = "user_role_assignments"
    __table_args__ = (
        UniqueConstraint("user_id", "client_id", "role", name="uq_user_role_assignments"),
        ForeignKeyConstraint(["client_id", "role"], ["client_roles.client_id", "client_roles.name"]),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    client_id: Mapped[str] = mapped_column(String, index=True)
    role: Mapped[str] = mapped_column(String)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Team(Base):
    """A named set of people that carries access and roles, so an admin
    manages "Support staff" once instead of person by person (Keycloak's
    groups). Teams nest: members of a sub-team also get everything its
    parent teams give.

    A team never widens the login group boundary: membership only counts
    for apps a person can already sign in to through their login group.
    """

    __tablename__ = "teams"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String, unique=True, index=True)
    description: Mapped[str | None] = mapped_column(String, nullable=True)
    parent_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("teams.id"), nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class TeamMember(Base):
    __tablename__ = "team_members"
    __table_args__ = (UniqueConstraint("team_id", "user_id", name="uq_team_members"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    team_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("teams.id"), index=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    # Membership ends by itself at this time; None = no end.
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # A manager can add and remove the team's people from their own account
    # page, without access to the admin console.
    is_manager: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class TeamAppAccess(Base):
    """Members of the team may sign in to this app when it restricts access
    (the team-wide form of ClientAccessGrant)."""

    __tablename__ = "team_app_access"
    __table_args__ = (UniqueConstraint("team_id", "client_id", name="uq_team_app_access"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    team_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("teams.id"), index=True)
    client_id: Mapped[str] = mapped_column(String, ForeignKey("clients.client_id"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class TeamRole(Base):
    """Members of the team hold this role on this app (the team-wide form of
    UserRoleAssignment)."""

    __tablename__ = "team_roles"
    __table_args__ = (
        UniqueConstraint("team_id", "client_id", "role", name="uq_team_roles"),
        ForeignKeyConstraint(["client_id", "role"], ["client_roles.client_id", "client_roles.name"]),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    team_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("teams.id"), index=True)
    client_id: Mapped[str] = mapped_column(String, index=True)
    role: Mapped[str] = mapped_column(String)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class RefreshToken(Base):
    __tablename__ = "refresh_tokens"
    # Logout and password reset find a user's live tokens (optionally for one client).
    __table_args__ = (Index("ix_refresh_tokens_user_client", "user_id", "client_id"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[str] = mapped_column(String)
    client_id: Mapped[str] = mapped_column(String, ForeignKey("clients.client_id"))
    resource_id: Mapped[str] = mapped_column(String)
    scope: Mapped[str] = mapped_column(String, default="")
    token_hash: Mapped[str] = mapped_column(String, unique=True, index=True)
    rotated_from: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # Copied from the sign-in, so a token can still be checked here if Redis
    # loses its copy.
    auth_time: Mapped[int | None] = mapped_column(Integer, nullable=True)
    sid: Mapped[str | None] = mapped_column(String, nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class WebAuthnCredential(Base):
    """A passkey registered by a user -- an additional login method alongside
    password + TOTP, not a replacement for either.
    """

    __tablename__ = "webauthn_credentials"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    credential_id: Mapped[bytes] = mapped_column(LargeBinary, unique=True, index=True)
    public_key: Mapped[bytes] = mapped_column(LargeBinary)
    sign_count: Mapped[int] = mapped_column(Integer, default=0)
    transports: Mapped[list[str]] = mapped_column(JSON, default=list)
    nickname: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AuditEvent(Base):
    """One entry of the admin console's Activity log (see app/audit.py).

    Written in the background, after the event has already gone to stdout,
    so recording one never slows down the request that caused it. Old
    entries are pruned after Settings.audit_retention_days.
    """

    __tablename__ = "audit_events"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    ts: Mapped[float] = mapped_column(Float, index=True)
    level: Mapped[str] = mapped_column(String(16))
    event: Mapped[str] = mapped_column(String, index=True)
    # Everything else the event carried (client_id, email, ip, ...).
    data: Mapped[dict] = mapped_column(JSON, default=dict)
