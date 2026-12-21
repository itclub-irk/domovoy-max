import { useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Api, ApiError, type ChatOut } from "@/lib/api";
import { Page, Topbar } from "@/components/Layout";
import { PageHeading } from "@/components/PageHeading";
import { Modal } from "@/components/Modal";
import { Button } from "@/components/Button";
import { Restrict } from "@/components/Restrict";
import { useCanEdit } from "@/lib/rbac";
import { useToast } from "@/components/Toast";
import { cn } from "@/lib/cn";

type StatusFilter = "all" | "pending" | "active" | "disabled";

const TABS: { key: StatusFilter; label: string }[] = [
  { key: "all", label: "Все" },
  { key: "pending", label: "Ожидают" },
  { key: "active", label: "Активные" },
  { key: "disabled", label: "Отключены" },
];

export default function Chats() {
  const [tab, setTab] = useState<StatusFilter>("pending");
  const all = useQuery({ queryKey: ["chats", "all"], queryFn: () => Api.chats() });
  const facets = useQuery({ queryKey: ["region", "geo-facets"], queryFn: Api.region.geoFacets });
  const [geoCity, setGeoCity] = useState("");
  const [geoMunicipality, setGeoMunicipality] = useState("");
  const [geoGroup, setGeoGroup] = useState("");
  const [geoTarget, setGeoTarget] = useState<ChatOut | null>(null);

  const filtered = useMemo(() => {
    if (!all.data) return [];
    let rows = all.data;
    if (tab !== "all") rows = rows.filter((c) => c.status === tab);
    if (geoCity) rows = rows.filter((c) => c.geo_city === geoCity);
    if (geoMunicipality) rows = rows.filter((c) => c.geo_municipality === geoMunicipality);
    if (geoGroup) rows = rows.filter((c) => (c.group_ids || []).includes(geoGroup));
    return rows;
  }, [all.data, tab, geoCity, geoMunicipality, geoGroup]);

  const counts = useMemo(() => {
    const c = { all: 0, pending: 0, active: 0, disabled: 0 } as Record<StatusFilter, number>;
    for (const x of all.data || []) {
      c.all++;
      if (x.status === "pending") c.pending++;
      else if (x.status === "active") c.active++;
      else if (x.status === "disabled") c.disabled++;
    }
    return c;
  }, [all.data]);

  const hasGeoFilters = geoCity || geoMunicipality || geoGroup;
  const facetSelect = "px-2 py-1.5 border border-line bg-surface text-12 text-ink-2";

  return (
    <>
      <Topbar crumbs={["Чаты"]} />
      <Page>
        <PageHeading
          kicker="Организация · Где работает бот"
          title="Чаты"
          tagline="Чаты MAX, в которых состоит бот. Регистрируются автоматически при добавлении бота. Групповые чаты ждут одобрения УК — до approve бот молча присутствует и отвечает только на @упоминание (проверь / помощь). Гео-разметка нужна для таргетинга рассылок по сегментам."
        />

        {/* Tabs */}
        <div className="anim-fade-up d-1 flex gap-1 border-b border-line mb-2">
          {TABS.map((t) => (
            <button
              key={t.key}
              onClick={() => setTab(t.key)}
              className={cn(
                "px-3 py-2 text-13 font-mono tracking-[0.02em] border-b-2 -mb-px transition-colors",
                tab === t.key
                  ? "border-accent text-ink-1"
                  : "border-transparent text-ink-3 hover:text-ink-2",
              )}
            >
              {t.label}
              <span className="ml-1.5 text-ink-4 num">{counts[t.key]}</span>
            </button>
          ))}
        </div>

        {/* Гео-фильтры (трек «Служба ЖКХ ИО») */}
        <div className="anim-fade-up d-1 flex flex-wrap items-center gap-2 mb-3">
          <span className="font-mono text-11 tracking-[0.04em] uppercase text-ink-4">гео:</span>
          <select value={geoCity} onChange={(e) => setGeoCity(e.target.value)} className={facetSelect}>
            <option value="">город — все</option>
            {(facets.data?.cities || []).map((v) => <option key={v} value={v}>{v}</option>)}
          </select>
          <select value={geoMunicipality} onChange={(e) => setGeoMunicipality(e.target.value)} className={facetSelect}>
            <option value="">муниципалитет — все</option>
            {(facets.data?.municipalities || []).map((v) => <option key={v} value={v}>{v}</option>)}
          </select>
          <select value={geoGroup} onChange={(e) => setGeoGroup(e.target.value)} className={facetSelect}>
            <option value="">группа — все</option>
            {(facets.data?.groups || []).map((g) => <option key={g.id} value={g.id}>{g.name}</option>)}
          </select>
          {hasGeoFilters && (
            <button
              onClick={() => { setGeoCity(""); setGeoMunicipality(""); setGeoGroup(""); }}
              className="font-mono text-11 text-ink-3 hover:text-danger px-2 py-1"
            >
              сбросить
            </button>
          )}
        </div>

        <div className="anim-fade-up d-2">
          <div className="grid grid-cols-[minmax(200px,2fr)_minmax(140px,1fr)_80px_100px_110px_minmax(150px,1fr)] gap-4 items-center px-1 py-3.5 border-b border-line font-mono text-11.5 tracking-[0.04em] uppercase text-ink-3 font-medium">
            <span>название</span>
            <span>external id</span>
            <span>тип</span>
            <span>статус</span>
            <span>права бота</span>
            <span className="text-right">действия</span>
          </div>

          {all.isLoading ? (
            <div className="py-10 text-center font-mono text-13 text-ink-3">загрузка…</div>
          ) : filtered.length === 0 ? (
            <Empty tab={tab} />
          ) : (
            filtered.map((c) => <ChatRow key={c.id} c={c} onGeo={() => setGeoTarget(c)} />)
          )}
        </div>
      </Page>

      {geoTarget && <GeoModal chat={geoTarget} onClose={() => setGeoTarget(null)} />}
    </>
  );
}

function GeoModal({ chat, onClose }: { chat: ChatOut; onClose: () => void }) {
  const qc = useQueryClient();
  const toast = useToast();
  const facets = useQuery({ queryKey: ["region", "geo-facets"], queryFn: Api.region.geoFacets });
  const [city, setCity] = useState(chat.geo_city || "");
  const [municipality, setMunicipality] = useState(chat.geo_municipality || "");
  const [district, setDistrict] = useState(chat.geo_district || "");
  const [address, setAddress] = useState(chat.geo_address || "");
  const [ukName, setUkName] = useState(chat.geo_uk_name || "");
  const [groups, setGroups] = useState(
    (chat.group_ids || [])
      .map((gid) => facets.data?.groups.find((g) => g.id === gid)?.name)
      .filter((n): n is string => !!n)
      .join(", "),
  );

  const mut = useMutation({
    mutationFn: () => Api.region.updateChatGeo(chat.id, {
      geo_city: city.trim() || null,
      geo_municipality: municipality.trim() || null,
      geo_district: district.trim() || null,
      geo_address: address.trim() || null,
      geo_uk_name: ukName.trim() || null,
      groups: groups.split(",").map((g) => g.trim()).filter(Boolean),
    }),
    onSuccess: () => {
      toast({ title: "Гео-разметка сохранена", kind: "ok" });
      qc.invalidateQueries({ queryKey: ["chats", "all"] });
      qc.invalidateQueries({ queryKey: ["region", "geo-facets"] });
      onClose();
    },
    onError: (e: Error) => toast({ title: "Не удалось сохранить", body: e.message, kind: "danger" }),
  });

  const inputCls = "w-full mb-4 px-3 py-2.5 border border-line bg-surface text-13 text-ink-1 focus:border-accent focus:outline-none";
  const labelCls = "font-mono text-11.5 tracking-[0.04em] text-ink-3 uppercase block mb-2";

  return (
    <Modal open onClose={onClose} className="w-[520px]">
      <h2 className="font-semibold text-[22px] -tracking-[0.015em] text-ink-1 mb-1">Гео-разметка</h2>
      <div className="font-mono text-11.5 text-ink-3 mb-6">{chat.title || "(без названия)"} · {chat.external_chat_id}</div>

      <label className={labelCls}>город</label>
      <input value={city} onChange={(e) => setCity(e.target.value)} placeholder="Примерск" className={inputCls} />
      <label className={labelCls}>муниципалитет</label>
      <input value={municipality} onChange={(e) => setMunicipality(e.target.value)} placeholder="Примерский район" className={inputCls} />
      <label className={labelCls}>район</label>
      <input value={district} onChange={(e) => setDistrict(e.target.value)} placeholder="Октябрьский" className={inputCls} />
      <label className={labelCls}>адрес</label>
      <input value={address} onChange={(e) => setAddress(e.target.value)} placeholder="ул. Ленина, 12" className={inputCls} />
      <label className={labelCls}>УК</label>
      <input value={ukName} onChange={(e) => setUkName(e.target.value)} placeholder="ООО «УК Пример»" className={inputCls} />
      <label className={labelCls}>группы (через запятую, создаются на лету)</label>
      <input value={groups} onChange={(e) => setGroups(e.target.value)} placeholder="выштаг, дома-новостройки" className={inputCls} />

      <div className="flex justify-end">
        <div className="flex">
          <Button onClick={onClose}>Отмена</Button>
          <Button variant="primary" sign="✓" className="border-l-0" disabled={mut.isPending} onClick={() => mut.mutate()}>
            {mut.isPending ? "…" : "Сохранить"}
          </Button>
        </div>
      </div>
    </Modal>
  );
}

function ChatRow({ c, onGeo }: { c: ChatOut; onGeo: () => void }) {
  const qc = useQueryClient();
  const canEdit = useCanEdit();
  const [busy, setBusy] = useState<"approve" | "disable" | "rights" | null>(null);
  const [err, setErr] = useState<string | null>(null);

  const approve = useMutation({
    mutationFn: () => Api.chatApprove(c.id),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["chats", "all"] }),
    onError: (e: unknown) =>
      setErr(e instanceof ApiError ? e.message : "Не удалось одобрить"),
    onSettled: () => setBusy(null),
  });

  const disable = useMutation({
    mutationFn: () => Api.chatDisable(c.id),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["chats", "all"] }),
    onError: (e: unknown) =>
      setErr(e instanceof ApiError ? e.message : "Не удалось отключить"),
    onSettled: () => setBusy(null),
  });

  const checkRights = useMutation({
    mutationFn: () => Api.chatCheckBotRights(c.id),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["chats", "all"] }),
    onError: (e: unknown) =>
      setErr(e instanceof ApiError ? e.message : "Не удалось проверить права"),
    onSettled: () => setBusy(null),
  });

  const onApprove = () => {
    setErr(null);
    setBusy("approve");
    approve.mutate();
  };
  const onDisable = () => {
    setErr(null);
    if (!confirm(`Отключить чат «${c.title || c.external_chat_id}»? Бот перестанет в нём работать.`)) {
      return;
    }
    setBusy("disable");
    disable.mutate();
  };

  return (
    <div className="grid grid-cols-[minmax(200px,2fr)_minmax(140px,1fr)_80px_100px_110px_minmax(150px,1fr)] gap-4 items-center px-1 py-3.5 border-b border-line-soft hover:bg-surface2 transition-colors">
      <span className="text-14 text-ink-1">
        {c.title || <span className="text-ink-3 italic">(без названия)</span>}
        {(c.geo_city || c.geo_municipality || c.geo_district || c.geo_uk_name) && (
          <span className="block font-mono text-10 text-ink-4 mt-0.5">
            {[c.geo_city, c.geo_municipality, c.geo_district, c.geo_uk_name].filter(Boolean).join(" · ")}
          </span>
        )}
      </span>
      <span className="font-mono text-12 text-ink-2 num">{c.external_chat_id}</span>
      <span className="font-mono text-12 text-ink-2">
        {c.chat_type === "dialog" ? "личный" : c.chat_type === "chat" ? "групповой" : c.chat_type}
      </span>
      <StatusBadge status={c.status} />
      <BotRightsBadge
        chatType={c.chat_type}
        hasRights={c.bot_has_admin_rights}
        checkedAt={c.bot_rights_checked_at}
        busy={busy === "rights"}
        onCheck={() => {
          setErr(null);
          setBusy("rights");
          checkRights.mutate();
        }}
        canEdit={canEdit}
      />
      <div className="flex items-center justify-end gap-2 min-h-[28px]">
        {err && <span className="text-11 text-danger truncate" title={err}>{err}</span>}
        <Restrict min="operator">
          <button
            onClick={onGeo}
            className="font-mono text-11 px-2.5 py-1 border border-line rounded-sm hover:bg-surface2 transition-colors"
            title="Гео-разметка чата (город/муниципалитет/группы) для таргетинга рассылок"
          >
            гео
          </button>
        </Restrict>
        <Restrict min="tenant_admin">
          {c.status !== "active" && (
            <button
              onClick={onApprove}
              disabled={busy !== null || !canEdit}
              className="font-mono text-11 px-2.5 py-1 border border-line rounded-sm hover:bg-accent hover:text-ink-on-accent hover:border-accent disabled:opacity-40 disabled:cursor-not-allowed transition-colors"
              title="Одобрить чат — бот начнёт работать"
            >
              {busy === "approve" ? "…" : "Одобрить"}
            </button>
          )}
          {c.status !== "disabled" && c.status !== "pending" && (
            <button
              onClick={onDisable}
              disabled={busy !== null || !canEdit}
              className="font-mono text-11 px-2.5 py-1 border border-line rounded-sm hover:bg-surface2 hover:border-ink-3 disabled:opacity-40 disabled:cursor-not-allowed transition-colors"
              title="Отключить чат — бот перестанет работать"
            >
              {busy === "disable" ? "…" : "Отключить"}
            </button>
          )}
          {c.status === "pending" && (
            <button
              onClick={onDisable}
              disabled={busy !== null || !canEdit}
              className="font-mono text-11 px-2.5 py-1 border border-line rounded-sm hover:bg-surface2 hover:border-ink-3 disabled:opacity-40 disabled:cursor-not-allowed transition-colors"
              title="Отклонить заявку"
            >
              {busy === "disable" ? "…" : "Отклонить"}
            </button>
          )}
        </Restrict>
      </div>
    </div>
  );
}

function BotRightsBadge({
  chatType, hasRights, checkedAt, busy, onCheck, canEdit,
}: {
  chatType: string;
  hasRights: boolean | null;
  checkedAt: string | null;
  busy: boolean;
  onCheck: () => void;
  canEdit: boolean;
}) {
  if (chatType === "dialog") {
    return <span className="font-mono text-11 text-ink-4">— н/п</span>;
  }
  const checkedTip = checkedAt ? `проверено ${new Date(checkedAt).toLocaleString("ru-RU")}` : "не проверялось";
  let label: React.ReactNode;
  if (hasRights === null) {
    label = <span className="font-mono text-11 text-ink-3">? не проверено</span>;
  } else if (hasRights) {
    label = <span className="font-mono text-11 text-accent">● админ</span>;
  } else {
    label = <span className="font-mono text-11 text-warn">⚠ не админ</span>;
  }
  return (
    <span className="flex items-center gap-1.5">
      <span title={checkedTip}>{label}</span>
      {canEdit && (
        <button
          onClick={onCheck}
          disabled={busy}
          className="font-mono text-10 px-1.5 py-0.5 border border-line text-ink-3 rounded-sm hover:bg-surface2 hover:text-ink-1 disabled:opacity-40 transition-colors"
          title="Спросить у МАКС, есть ли у бота админ-роль в этом чате"
        >
          {busy ? "…" : "↻"}
        </button>
      )}
    </span>
  );
}

function StatusBadge({ status }: { status: ChatOut["status"] }) {
  if (status === "active") {
    return <span className="font-mono text-11 text-accent">● активен</span>;
  }
  if (status === "pending") {
    return <span className="font-mono text-11 text-warn">◐ ждёт</span>;
  }
  if (status === "disabled") {
    return <span className="font-mono text-11 text-ink-4">○ отключён</span>;
  }
  return <span className="font-mono text-11 text-ink-3">{status}</span>;
}

function Empty({ tab }: { tab: StatusFilter }) {
  const msg =
    tab === "pending"
      ? "Нет чатов, ожидающих одобрения."
      : tab === "active"
      ? "Нет активных чатов."
      : tab === "disabled"
      ? "Нет отключённых чатов."
      : "Чатов пока нет.";
  return (
    <div className="py-16 text-center border-b border-line-soft">
      <div className="font-mono text-[42px] text-ink-3 mb-3.5">— · —</div>
      <h3 className="font-medium text-16 text-ink-2 mb-1.5">{msg}</h3>
      <p className="text-13.5 text-ink-3 max-w-[42ch] mx-auto">
        Добавьте бота в любой групповой или начните личный диалог — чат появится автоматически.
      </p>
    </div>
  );
}
