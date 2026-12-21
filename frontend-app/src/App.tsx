import { useEffect, useState } from "react";
import { Navigate, Outlet, Route, Routes, useLocation } from "react-router-dom";
import { getMustChangePassword, hasAccessToken } from "@/lib/auth";
import { ensureSession } from "@/lib/api";
import { Layout } from "@/components/Layout";
import Login from "@/pages/Login";
import Dashboard from "@/pages/Dashboard";
import Analytics from "@/pages/Analytics";
import Bots from "@/pages/Bots";
import Chats from "@/pages/Chats";
import Dictionary from "@/pages/Dictionary";
import Policy from "@/pages/Policy";
import Phishing from "@/pages/Phishing";
import WhitelistPage from "@/pages/WhitelistPage";
import Violations from "@/pages/Violations";
import Mutes from "@/pages/Mutes";
import UnblockRequests from "@/pages/UnblockRequests";
import Topics from "@/pages/Topics";
import Contacts from "@/pages/Contacts";
import Broadcasts from "@/pages/Broadcasts";
import Audit from "@/pages/Audit";
import Security from "@/pages/Security";
import Users from "@/pages/Users";
import Stub from "@/pages/Stub";
import AiUsage from "@/pages/AiUsage";
import FaqPage from "@/pages/Faq";
import Tenants from "@/pages/Tenants";
import Settings from "@/pages/Settings";
import JoinSpam from "@/pages/JoinSpam";
import RegionLists from "@/pages/RegionLists";
import MembersRemove from "@/pages/MembersRemove";
import UkRepresentatives from "@/pages/UkRepresentatives";
import RegionAdmins from "@/pages/RegionAdmins";
import JoinRequests from "@/pages/JoinRequests";
import ForcePasswordChange from "@/pages/ForcePasswordChange";

export default function App() {
  return (
    <Routes>
      <Route path="/login" element={<Login />} />
      <Route element={<Authed />}>
        <Route element={<LayoutRoute />}>
          <Route path="/" element={<Dashboard />} />
          <Route path="/analytics" element={<Analytics />} />
          <Route path="/bots" element={<Bots />} />
          <Route path="/chats" element={<Chats />} />
          <Route path="/moderation/policy" element={<Policy />} />
          <Route path="/moderation/dictionary" element={<Dictionary />} />
          <Route path="/moderation/phishing" element={<Phishing />} />
          <Route path="/moderation/whitelist" element={<WhitelistPage />} />
          <Route path="/moderation/violations" element={<Violations />} />
          <Route path="/moderation/mutes" element={<Mutes />} />
          <Route path="/moderation/unblock-requests" element={<UnblockRequests />} />
          <Route path="/emergency/topics" element={<Topics />} />
          <Route path="/emergency/contacts" element={<Contacts />} />
          <Route path="/emergency/log" element={<Stub title="Журнал срабатываний" crumbs={["Экстренные", "Журнал"]} />} />
          <Route path="/broadcasts" element={<Broadcasts />} />
          <Route path="/broadcasts/scheduled" element={<Stub title="Запланированные рассылки" crumbs={["Рассылки", "Запланированные"]} />} />
          <Route path="/region/lists" element={<RegionLists />} />
          <Route path="/region/joinspam" element={<JoinSpam />} />
          <Route path="/region/members" element={<MembersRemove />} />
          <Route path="/region/representatives" element={<UkRepresentatives />} />
          <Route path="/region/admins" element={<RegionAdmins />} />
          <Route path="/region/join-requests" element={<JoinRequests />} />
          <Route path="/ai-usage" element={<AiUsage />} />
          <Route path="/ai/faq" element={<FaqPage />} />
          <Route path="/audit" element={<Audit />} />
          <Route path="/users" element={<Users />} />
          <Route path="/admin/tenants" element={<Tenants />} />
          <Route path="/settings" element={<Settings />} />
          <Route path="/settings/security" element={<Security />} />
        </Route>
      </Route>
      <Route path="*" element={<Navigate to="/" replace />} />
    </Routes>
  );
}

function Authed() {
  const location = useLocation();
  // access после перезагрузки страницы пуст (он только в памяти) — сессию
  // восстанавливаем refresh-запросом по httpOnly-cookie.
  const [ready, setReady] = useState(hasAccessToken());
  const [ok, setOk] = useState(hasAccessToken());

  useEffect(() => {
    if (ready) return;
    let alive = true;
    ensureSession().then((value) => {
      if (!alive) return;
      setOk(value);
      setReady(true);
    });
    return () => { alive = false; };
  }, [ready]);

  if (!ready) {
    return (
      <div className="min-h-screen flex items-center justify-center font-mono text-12 text-ink-3">
        загрузка сессии…
      </div>
    );
  }
  if (!ok) {
    return <Navigate to="/login" replace state={{ from: location }} />;
  }
  if (getMustChangePassword()) {
    return <ForcePasswordChange />;
  }
  return <Outlet />;
}

function LayoutRoute() {
  return <Layout><Outlet /></Layout>;
}
