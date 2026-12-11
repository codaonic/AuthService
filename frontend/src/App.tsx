import { Navigate, Route, Routes, useLocation } from "react-router-dom";
import { AdminProvider, useAdmin } from "./AdminContext";
import { Layout } from "./components/Layout";
import { ToastProvider } from "./components/ToastProvider";
import { Login } from "./pages/Login";
import { Setup } from "./pages/Setup";
import { Dashboard } from "./pages/Dashboard";
import { Applications } from "./pages/Applications";
import { Resources } from "./pages/Resources";
import { Users } from "./pages/Users";
import { Teams } from "./pages/Teams";
import { GroupPage, Groups } from "./pages/Groups";
import { AuditLog } from "./pages/AuditLog";
import { Analytics } from "./pages/Analytics";
import { Account } from "./pages/Account";

function RequireAdmin({ children }: { children: JSX.Element }) {
  const { admin, loading, needsSetup } = useAdmin();
  const location = useLocation();

  if (needsSetup === null || loading) return null;
  if (needsSetup) return <Navigate to="/admin/setup" replace />;
  if (!admin) return <Navigate to="/admin/login" state={{ from: location }} replace />;
  return children;
}

function RequireSetup({ children }: { children: JSX.Element }) {
  const { needsSetup, admin } = useAdmin();

  if (needsSetup === null) return null;
  if (!needsSetup) return <Navigate to={admin ? "/admin" : "/admin/login"} replace />;
  return children;
}

function LoginRoute() {
  const { needsSetup } = useAdmin();

  if (needsSetup === null) return null;
  if (needsSetup) return <Navigate to="/admin/setup" replace />;
  return <Login />;
}

function AppRoutes() {
  return (
    <Routes>
      <Route path="/admin/setup" element={<RequireSetup><Setup /></RequireSetup>} />
      <Route path="/admin/login" element={<LoginRoute />} />
      <Route
        path="/admin"
        element={
          <RequireAdmin>
            <Layout>
              <Dashboard />
            </Layout>
          </RequireAdmin>
        }
      />
      <Route
        path="/admin/clients"
        element={
          <RequireAdmin>
            <Layout>
              <Applications />
            </Layout>
          </RequireAdmin>
        }
      />
      <Route
        path="/admin/resources"
        element={
          <RequireAdmin>
            <Layout>
              <Resources />
            </Layout>
          </RequireAdmin>
        }
      />
      <Route
        path="/admin/users"
        element={
          <RequireAdmin>
            <Layout>
              <Users />
            </Layout>
          </RequireAdmin>
        }
      />
      <Route
        path="/admin/groups"
        element={
          <RequireAdmin>
            <Layout>
              <Groups />
            </Layout>
          </RequireAdmin>
        }
      />
      <Route
        path="/admin/groups/:name"
        element={
          <RequireAdmin>
            <Layout>
              <GroupPage />
            </Layout>
          </RequireAdmin>
        }
      />
      <Route path="/admin/pools" element={<Navigate to="/admin/groups" replace />} />
      <Route
        path="/admin/teams"
        element={
          <RequireAdmin>
            <Layout>
              <Teams />
            </Layout>
          </RequireAdmin>
        }
      />
      <Route
        path="/admin/analytics"
        element={
          <RequireAdmin>
            <Layout>
              <Analytics />
            </Layout>
          </RequireAdmin>
        }
      />
      <Route
        path="/admin/audit"
        element={
          <RequireAdmin>
            <Layout>
              <AuditLog />
            </Layout>
          </RequireAdmin>
        }
      />
      <Route
        path="/admin/account"
        element={
          <RequireAdmin>
            <Layout>
              <Account />
            </Layout>
          </RequireAdmin>
        }
      />
      <Route path="*" element={<Navigate to="/admin" replace />} />
    </Routes>
  );
}

export function App() {
  return (
    <AdminProvider>
      <ToastProvider>
        <AppRoutes />
      </ToastProvider>
    </AdminProvider>
  );
}
