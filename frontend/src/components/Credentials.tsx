import { useEffect, useState } from "react";
import { api, Client, SystemEndpoints } from "../api";
import { CopyableId } from "./CopyableId";

/** What an application is configured with, laid out the same way for every
 * kind of application: issuer, client ID, client secret (or why there is
 * none), and where sign-in returns to. `secret` is only known right after
 * creation or rotation -- it is never stored in readable form. */
export function Credentials({ client, secret }: { client: Client; secret?: string | null }) {
  const [endpoints, setEndpoints] = useState<SystemEndpoints | null>(null);
  useEffect(() => {
    api.get<SystemEndpoints>("/system/endpoints").then(setEndpoints);
  }, []);

  const confidential = client.client_type === "confidential";
  const service = !client.grant_types.includes("authorization_code");

  return (
    <dl className="credentials">
      <dt>Issuer</dt>
      <dd>{endpoints ? <CopyableId value={endpoints.issuer} max={60} /> : "…"}</dd>

      <dt>Discovery</dt>
      <dd>{endpoints ? <CopyableId value={endpoints.openid_configuration} max={60} /> : "…"}</dd>

      <dt>Client ID</dt>
      <dd>
        <CopyableId value={client.client_id} max={60} />
      </dd>

      <dt>Client secret</dt>
      <dd>
        {!confidential ? (
          <span className="credentials__note">
            None. This application can't keep a secret, so it signs in with PKCE (S256), the standard for mobile,
            browser and desktop apps (RFC 8252, OAuth 2.1).
          </span>
        ) : secret ? (
          <>
            <CopyableId value={secret} max={60} />
            <span className="credentials__warn">Shown once. Store it in your server's environment, never in an app.</span>
          </>
        ) : (
          <span className="credentials__note">Set. Only its hash is stored; generate a new one if it's lost.</span>
        )}
      </dd>

      <dt>Signs in with</dt>
      <dd>
        {service
          ? "Client credentials (client ID + secret), no person signs in"
          : confidential
            ? "Authorization code + PKCE, code exchanged on your server with the secret"
            : "Authorization code + PKCE, no secret"}
      </dd>

      {!service && (
        <>
          <dt>Returns to</dt>
          <dd>
            {client.redirect_uris.length ? (
              <ul className="credentials__list">
                {client.redirect_uris.map((u) => (
                  <li key={u}>
                    <code>{u}</code>
                  </li>
                ))}
              </ul>
            ) : (
              <span className="credentials__note">No redirect address yet</span>
            )}
          </dd>
        </>
      )}
    </dl>
  );
}
