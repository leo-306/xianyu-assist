import React, { useEffect, useMemo, useState } from 'react';
import { createPortal } from 'react-dom';
import { CalendarClock, CheckCircle2, Eye, FileUp, Image as ImageIcon, Loader2, Pencil, RefreshCw, Rocket, Save, ShieldAlert, Sparkles, Trash2, X } from 'lucide-react';
import {
  CatalogEntry,
  PipelineConfig,
  PublishProfile,
  SchedulerAccountConfig,
  createPublishProfile,
  deleteCatalogEntry,
  deletePublishProfile,
  getAccountDetails,
  getCatalog,
  getDeliveryLinkStatuses,
  getCatalogCover,
  getComplianceWordlist,
  getGeminiBridgeStatus,
  getPublishProfiles,
  getShelfScheduler,
  importCatalog,
  previewCatalogEntry,
  publishCatalogEntry,
  runFollowupCheck,
  runRepublishCheck,
  runSchedulerPolish,
  runShelfSchedulerTick,
  saveComplianceWordlist,
  saveShelfScheduler,
  updateCatalogPrepared,
} from '../services/api';
import { confirmAction, notify } from '../services/feedback';
import { AccountDetail } from '../types';
import { SectionHeader } from './ui';

const DEFAULT_PIPELINE: PipelineConfig = {
  compliance_mode: 'strict',
  title_mode: 'raw',
  description_mode: 'raw',
  cover_mode: 'provided',
  card_theme: 'warm_paper',
};

const LEVEL_STYLE: Record<string, string> = {
  GREEN: 'bg-emerald-100 text-emerald-700',
  YELLOW: 'bg-amber-100 text-amber-700',
  RED: 'bg-red-100 text-red-700',
};
const LEVEL_TEXT: Record<string, string> = { GREEN: '绿·可上架', YELLOW: '黄·需脱敏', RED: '红·已拦截' };

const STATUS_TEXT: Record<string, string> = {
  preparing: '后台生成图文入池中…',
  preparing_draft: '爆款复刻生成中…',
  draft: '待补全·暂不上架',
  ready: '已入池·待定时上架',
  published: '已上架',
  failed: '异常待处理',
  blocked: '红线拦截',
};

// 本地即时提示词表；最终以服务端合规检测与自定义词库结果为准
const RED_HINT = ['比特币', '虚拟货币', '矿机', '外挂', '修改器', '私服', '代挂', '盗版', '加微信', '微信号'];
const YELLOW_HINT = ['网赚', '日入', '月入', '暴利', '无脑', '揭秘', '免授权', '破解'];
const hintLevel = (text: string, extraRed: string[] = [], extraYellow: string[] = []) => {
  const norm = text.replace(/\s+/g, '').toLowerCase();
  if ([...RED_HINT, ...extraRed].some(w => w && norm.includes(w.toLowerCase()))) return 'RED';
  if ([...YELLOW_HINT, ...extraYellow].some(w => w && norm.includes(w.toLowerCase()))) return 'YELLOW';
  return 'GREEN';
};

const parseImportLine = (line: string) => {
  const parts = (line.includes('|') ? line.split('|') : line.split(',')).map(x => x.trim());
  const [title = '', price = '', delivery = '', image = ''] = parts;
  return { raw_title: title, price: Number(price), delivery_content: delivery, image_url: image };
};

const SelectField: React.FC<{
  label: string; value: string; onChange: (v: string) => void; options: Array<[string, string]>;
}> = ({ label, value, onChange, options }) => (
  <label className="block">
    <span className="field-label">{label}</span>
    <select className="ios-input w-full rounded-md px-3 py-2 text-sm" value={value} onChange={e => onChange(e.target.value)}>
      {options.map(([v, t]) => <option key={v} value={v}>{t}</option>)}
    </select>
  </label>
);

const PublishCenter: React.FC = () => {
  const [accounts, setAccounts] = useState<AccountDetail[]>([]);
  const [cookieId, setCookieId] = useState('');
  const [profiles, setProfiles] = useState<PublishProfile[]>([]);
  const [profileId, setProfileId] = useState<number | null>(null);
  const [pipeline, setPipeline] = useState<PipelineConfig>(DEFAULT_PIPELINE);
  const [catalog, setCatalog] = useState<CatalogEntry[]>([]);
  const [deliveryStatuses, setDeliveryStatuses] = useState<Record<string, string>>({});
  const [showImportModal, setShowImportModal] = useState(false);
  const [importText, setImportText] = useState('');
  const [autoPrepareOnImport, setAutoPrepareOnImport] = useState(true);
  const [checkLinksOnImport, setCheckLinksOnImport] = useState(false);
  const [busyId, setBusyId] = useState<number | null>(null);
  const [importing, setImporting] = useState(false);
  const [preview, setPreview] = useState<{ id: number; title: string; desc: string; cover?: string; level: string; warnings: string[] } | null>(null);
  const [editEntry, setEditEntry] = useState<CatalogEntry | null>(null);
  const [editTitle, setEditTitle] = useState('');
  const [editDesc, setEditDesc] = useState('');
  const [editPrice, setEditPrice] = useState('');
  const [editDelivery, setEditDelivery] = useState('');
  const [savingEdit, setSavingEdit] = useState(false);
  const [sched, setSched] = useState<SchedulerAccountConfig | null>(null);
  const [schedLast, setSchedLast] = useState<Record<string, any>>({});
  const [polishLast, setPolishLast] = useState<Record<string, any>>({});
  const [polishingNow, setPolishingNow] = useState(false);
  const [profileName, setProfileName] = useState('');
  const [showWordlist, setShowWordlist] = useState(false);
  const [showPrompts, setShowPrompts] = useState(false);
  const [customRed, setCustomRed] = useState('');
  const [customYellow, setCustomYellow] = useState('');
  const [customRep, setCustomRep] = useState('');
  const [builtinCounts, setBuiltinCounts] = useState({ red: 0, yellow: 0, replacements: 0 });
  const [geminiBridgeOnline, setGeminiBridgeOnline] = useState<boolean | null>(null);

  const loadCatalog = async (cid = cookieId) => {
    const res = await getCatalog(cid || undefined);
    setCatalog(res.items || []);
    if (cid) {
      const links = await getDeliveryLinkStatuses(cid);
      setDeliveryStatuses(Object.fromEntries(links.items.map(item => [item.item_id, item.status])));
    }
  };

  const loadSched = async (cid = cookieId) => {
    if (!cid) { setSched(null); return; }
    const res = await getShelfScheduler();
    setSched(res.accounts[cid] || null);
    setSchedLast(res.last_run || {});
    setPolishLast(res.last_polish || {});
  };

  const loadWordlist = async () => {
    const wl = await getComplianceWordlist();
    setCustomRed((wl.custom.red || []).join(', '));
    setCustomYellow((wl.custom.yellow || []).join(', '));
    setCustomRep(Object.entries(wl.custom.replacements || {}).map(([k, v]) => `${k}=${v}`).join('\n'));
    setBuiltinCounts(wl.builtin_counts || { red: 0, yellow: 0, replacements: 0 });
  };

  useEffect(() => {
    (async () => {
      const [accs, profs, bridge] = await Promise.all([
        getAccountDetails(),
        getPublishProfiles(),
        getGeminiBridgeStatus().catch(() => ({ success: false, online: false })),
      ]);
      setAccounts(accs);
      const profList = profs.profiles || [];
      setProfiles(profList);
      setGeminiBridgeOnline(Boolean(bridge?.online));
      const first = accs[0]?.id || '';
      setCookieId(first);
      await Promise.all([loadCatalog(first), loadSched(first), loadWordlist()]);
    })().catch(() => notify('加载发布中心失败', 'error'));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // 当池中有条目正在后台生成标题/正文/封面图时，每 3 秒自动刷新状态
  const hasPreparing = useMemo(
    () => catalog.some(c => c.status === 'preparing' || c.status === 'preparing_draft'),
    [catalog],
  );
  useEffect(() => {
    if (!hasPreparing) return undefined;
    const timer = window.setInterval(() => {
      void loadCatalog(cookieId);
    }, 3000);
    return () => window.clearInterval(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [hasPreparing, cookieId]);

  const applyProfile = (id: number | null) => {
    setProfileId(id);
    if (id === null) {
      setPipeline(DEFAULT_PIPELINE);
      return;
    }
    const p = profiles.find(x => x.id === id);
    if (p) setPipeline({ ...DEFAULT_PIPELINE, ...p.config });
  };

  const switchToAiPreset = () => {
    const geminiProf = profiles.find(p => p.config.cover_mode === 'gemini_raw');
    if (geminiProf && geminiBridgeOnline) {
      applyProfile(geminiProf.id);
      return;
    }
    const aiProf = profiles.find(p => p.config.title_mode === 'ai' && p.config.cover_mode === 'ai_card');
    if (aiProf) {
      applyProfile(aiProf.id);
    } else {
      setProfileId(null);
      setPipeline({
        compliance_mode: 'strict',
        title_mode: 'ai',
        description_mode: 'ai',
        cover_mode: geminiBridgeOnline ? 'gemini_raw' : 'ai_card',
        card_theme: 'warm_paper',
      });
    }
  };

  const extraRedList = useMemo(() => customRed.split(/[,，\n]/).map(x => x.trim()).filter(Boolean), [customRed]);
  const extraYellowList = useMemo(() => customYellow.split(/[,，\n]/).map(x => x.trim()).filter(Boolean), [customYellow]);

  // 支持多行文本/CSV：原始标题 | 售价 | 网盘发货内容 | 可选图片URL
  const parsed = useMemo(() => importText.split('\n').map(l => l.trim()).filter(Boolean).map(line => {
    const row = parseImportLine(line);
    return { ...row, level: hintLevel(row.raw_title, extraRedList, extraYellowList) };
  }), [importText, extraRedList, extraYellowList]);

  const handleImport = async () => {
    const valid = parsed.filter(p => p.raw_title && Number.isFinite(p.price) && p.price >= 0);
    if (!cookieId || valid.length === 0) { notify('请选择账号并按「标题 | 售价 | 发货内容 | 图片URL」格式填写', 'error'); return; }
    setImporting(true);
    try {
      const res = await importCatalog({
        cookie_id: cookieId,
        profile_id: profileId,
        pipeline,
        auto_prepare: autoPrepareOnImport,
        check_delivery_links: checkLinksOnImport,
        items: valid.map(({ level: _l, ...rest }) => rest),
      });
      const blocked = res.results.filter(r => r.status === 'blocked').length;
      const deadLinks = res.results.filter(r => r.delivery_check?.status === 'dead').length;
      const msg = autoPrepareOnImport
        ? `已提交 ${res.results.length} 条入池，后台正在自动生成标题/描述/封面图（红线拦截 ${blocked} 条）`
        : `已原样导入 ${res.results.length} 条（红线拦截 ${blocked} 条）`;
      notify(`${msg}${checkLinksOnImport ? `，检测到明确死链 ${deadLinks} 条` : ''}`, blocked || deadLinks ? 'warning' : 'success');
      setImportText('');
      setShowImportModal(false);
      await loadCatalog();
    } catch (e: any) {
      notify(e?.response?.data?.detail || '导入失败', 'error');
    } finally {
      setImporting(false);
    }
  };

  const handleViewPrepared = async (entry: CatalogEntry) => {
    if (entry.prepared_title) {
      setBusyId(entry.id);
      try {
        let cover: string | undefined;
        if (entry.has_prepared_cover) {
          const c = await getCatalogCover(entry.id);
          if (c.success && c.cover_base64) cover = c.cover_base64;
        }
        setPreview({
          id: entry.id,
          title: entry.prepared_title,
          desc: entry.prepared_description || entry.description,
          cover,
          level: entry.compliance_level || 'GREEN',
          warnings: [],
        });
      } catch (e: any) {
        notify(e?.response?.data?.detail || e?.message || '读取预制图文失败', 'error');
      } finally {
        setBusyId(null);
      }
      return;
    }
    await handleRegenerate(entry);
  };

  const handleRegenerate = async (entry: CatalogEntry) => {
    setBusyId(entry.id);
    try {
      const res = await previewCatalogEntry(entry.id, { profile_id: profileId, pipeline });
      if (!res.success) { notify(res.message || '生成失败', 'error'); return; }
      setPreview({
        id: entry.id,
        title: res.final_title,
        desc: res.final_description,
        cover: res.cover_preview_base64,
        level: res.compliance?.risk_level || 'GREEN',
        warnings: res.warnings || [],
      });
      await loadCatalog();
    } catch (e: any) {
      notify(e?.response?.data?.detail || e?.message || '生成图文失败', 'error');
    } finally {
      setBusyId(null);
    }
  };

  const handlePublish = async (entry: CatalogEntry) => {
    const useTitle = entry.prepared_title || entry.raw_title;
    if (!await confirmAction(`立即发布「${useTitle}」并绑定自动发货？`, { title: '发布上架', confirmLabel: '立即发布' })) return;
    setBusyId(entry.id);
    // 若条目已有预制好的标题/描述/封面，直接零延迟采用预制成果上架；否则按当前面板开关生成上架
    const res = entry.prepared_title
      ? await publishCatalogEntry(entry.id)
      : await publishCatalogEntry(entry.id, { profile_id: profileId, pipeline });
    setBusyId(null);
    notify(res.success ? `发布成功：${res.item_id}` : `发布失败：${res.message}`, res.success ? 'success' : 'error');
    await loadCatalog();
  };

  const handleDelete = async (entry: CatalogEntry) => {
    await deleteCatalogEntry(entry.id);
    await loadCatalog();
  };

  const openEditModal = (entry: CatalogEntry) => {
    setEditEntry(entry);
    setEditTitle(entry.prepared_title || entry.raw_title);
    setEditDesc(entry.prepared_description || entry.description || '');
    setEditPrice(String(entry.price || 0.99));
    setEditDelivery(entry.delivery_content || '');
  };

  const handleSaveEdit = async (targetStatus: 'draft' | 'ready') => {
    if (!editEntry) return;
    const priceNum = Number(editPrice);
    if (!editTitle.trim() || !Number.isFinite(priceNum) || priceNum <= 0) {
      notify('请填写有效的商品标题与售价', 'error');
      return;
    }
    setSavingEdit(true);
    try {
      await updateCatalogPrepared(editEntry.id, {
        prepared_title: editTitle.trim(),
        prepared_description: editDesc.trim(),
        price: priceNum,
        delivery_content: editDelivery.trim(),
        status: targetStatus,
      });
      notify(
        targetStatus === 'ready'
          ? '已补全保存并转入待发池，将按每日配额自动排期上架！'
          : '已保存为待补全草稿（暂不自动上架）',
        'success',
      );
      setEditEntry(null);
      await loadCatalog();
    } catch {
      notify('保存失败，请检查字段格式', 'error');
    } finally {
      setSavingEdit(false);
    }
  };

  const saveProfile = async () => {
    if (!profileName.trim()) { notify('请填写预设名称', 'error'); return; }
    try {
      const res = await createPublishProfile({ name: profileName.trim(), config: pipeline });
      setProfileName('');
      const refreshed = (await getPublishProfiles()).profiles || [];
      setProfiles(refreshed);
      if (res?.id) setProfileId(res.id);
      notify('预设已保存', 'success');
    } catch {
      notify('保存失败（名称可能重复）', 'error');
    }
  };

  const removeCurrentProfile = async () => {
    if (!profileId) return;
    const cur = profiles.find(p => p.id === profileId);
    if (!cur) return;
    if (!await confirmAction(`删除预设「${cur.name}」？`, { title: '删除预设', confirmLabel: '删除', danger: true })) return;
    await deletePublishProfile(profileId);
    setProfileId(null);
    setProfiles((await getPublishProfiles()).profiles || []);
    notify('预设已删除', 'success');
  };

  const handleSaveWordlist = async () => {
    const replacements: Record<string, string> = {};
    customRep.split('\n').map(l => l.trim()).filter(Boolean).forEach(line => {
      const idx = line.indexOf('=');
      if (idx > 0) replacements[line.slice(0, idx).trim()] = line.slice(idx + 1).trim();
    });
    await saveComplianceWordlist({ red: extraRedList, yellow: extraYellowList, replacements });
    notify('自定义合规词库已保存生效', 'success');
  };

  const defaultSched: SchedulerAccountConfig = {
    enabled: false, daily_quota: 3, window_start: '08:30', window_end: '22:00', min_gap_minutes: 30,
    prioritize_low_price: true, profile_id: null, polish_enabled: true, polish_times: '09:15,12:30,19:30',
    gemini_auto_replenish: false, gemini_cover_buffer: 8, gemini_min_interval_minutes: 15,
    stale_enabled: false, stale_days: 14, stale_action: 'downshelf', stale_dry_run: true,
    metrics_enabled: false, metrics_refresh_times: '13:00,21:30', audit_check_minutes: 90,
    auto_downshelf_audit_blocked: false, delivery_link_check_enabled: false,
    delivery_link_check_interval_hours: 24, auto_downshelf_dead_link: false, ops_alerts_enabled: false,
  };
  const s = sched || defaultSched;
  const patchSched = (patch: Partial<SchedulerAccountConfig>) => setSched({ ...s, ...patch });
  const curPolish = polishLast[cookieId];

  const aiUsed = pipeline.title_mode === 'ai' || pipeline.description_mode === 'ai' || pipeline.cover_mode === 'ai_card' || pipeline.cover_mode === 'gemini_raw';
  const readyCount = catalog.filter(c => c.status === 'ready').length;
  const draftCount = catalog.filter(c => c.status === 'draft').length;
  const geminiReadyCount = catalog.filter(c => c.status === 'ready' && c.cover_source === 'gemini_ready').length;
  const geminiPendingCount = catalog.filter(c => c.status === 'ready' && c.cover_source === 'gemini_pending').length;
  const preparingCount = catalog.filter(c => c.status === 'preparing' || c.status === 'preparing_draft').length;
  const publishedCount = catalog.filter(c => c.status === 'published').length;

  return (
    <div className="space-y-4">
      <section className="section-panel">
        <SectionHeader
          title="上架前流水线开关"
          description="每一环节独立可选：既可原样直通，也可选择「预设B-AI全自动」让系统自动生成标题、详情与封面卡片并存入待发池。"
          icon={Rocket}
          actions={(
            <div className="flex items-center gap-2">
              <button
                type="button"
                onClick={switchToAiPreset}
                className="ios-btn-secondary flex items-center gap-1.5 rounded-md px-3 py-1.5 text-xs text-amber-800"
              >
                <Sparkles className="h-3.5 w-3.5" />一键切为 AI 全自动生成
              </button>
              <button
                type="button"
                onClick={() => setShowPrompts(v => !v)}
                className="ios-btn-secondary flex items-center gap-1.5 rounded-md px-3 py-1.5 text-xs"
              >
                自定义 AI 提示词
              </button>
              <button
                type="button"
                onClick={() => setShowWordlist(v => !v)}
                className="ios-btn-secondary flex items-center gap-1.5 rounded-md px-3 py-1.5 text-xs"
              >
                <ShieldAlert className="h-3.5 w-3.5" />
                合规词库（红{builtinCounts.red + extraRedList.length}/黄{builtinCounts.yellow + extraYellowList.length}）
              </button>
            </div>
          )}
        />
        <div className="grid gap-3 p-4 md:grid-cols-4 xl:grid-cols-8">
          <SelectField label="发布账号" value={cookieId} onChange={v => { setCookieId(v); void loadCatalog(v); void loadSched(v); }}
            options={accounts.map(a => [a.id, a.nickname || a.remark || a.id] as [string, string])} />
          <SelectField label="命名预设" value={String(profileId ?? '')} onChange={v => applyProfile(v ? Number(v) : null)}
            options={[['', '（自定义组合）'], ...profiles.map(p => [String(p.id), p.name] as [string, string])]} />
          <SelectField label="合规检测" value={pipeline.compliance_mode} onChange={v => setPipeline({ ...pipeline, compliance_mode: v as any })}
            options={[['strict', '严格（红线拦截）'], ['warn', '仅告警'], ['off', '关闭']]} />
          <SelectField label="标题处理" value={pipeline.title_mode} onChange={v => setPipeline({ ...pipeline, title_mode: v as any })}
            options={[['raw', '原样直通'], ['template', '规则模板'], ['ai', 'AI 改写']]} />
          <SelectField label="正文处理" value={pipeline.description_mode} onChange={v => setPipeline({ ...pipeline, description_mode: v as any })}
            options={[['raw', '原样直通'], ['template', '拼接声明模板'], ['ai', 'AI 生成']]} />
          <SelectField label="封面图" value={pipeline.cover_mode} onChange={v => setPipeline({ ...pipeline, cover_mode: v as any })}
            options={[
              ['provided', '使用原图（免生图）'],
              ['template_card', '自动知识卡片（纯本地）'],
              ['ai_card', 'AI 提炼卡片（本地渲染）'],
              ['gemini_raw', 'Gemini AI 生图（可选）'],
            ]} />
          <SelectField label="封面视觉风格" value={pipeline.card_theme || (pipeline.cover_mode === 'gemini_raw' ? 'auto' : 'warm_paper')} onChange={v => setPipeline({ ...pipeline, card_theme: v as any })}
            options={pipeline.cover_mode === 'gemini_raw'
              ? [
                  ['auto', '自由高审美混搭（默认）'],
                  ['memo_note', '极简荧光笔便签风'],
                  ['editorial_card', '温暖现代界面/轻插画卡'],
                  ['desk_shot', '自然光桌面随手拍'],
                  ['minimal_zine', '极简留白卡片风'],
                ]
              : [
                  ['warm_paper', '米白书卷'],
                  ['sage_note', '清透豆绿'],
                  ['clean_white', '极简浅灰'],
                  ['dark_tech', '深色极客'],
                ]} />
          <SelectField label="第2张发货说明副图" value={pipeline.append_delivery_card ? '1' : '0'} onChange={v => setPipeline({ ...pipeline, append_delivery_card: v === '1' })}
            options={[['0', '不附加（仅首图）'], ['1', '自动附加说明卡']]} />
        </div>
        <div className="flex flex-wrap items-center gap-2 border-t border-gray-100 px-4 py-3 text-xs text-gray-500">
          {aiUsed ? <span className="text-amber-700">当前方案按需调用 AI（自动生成标题/描述/封面图）</span> : <span className="text-emerald-700">当前方案纯本地执行（零 Token 消耗）</span>}
          {geminiBridgeOnline !== null && (
            <span className={`rounded px-2 py-0.5 ${geminiBridgeOnline ? 'bg-indigo-50 text-indigo-700' : 'bg-gray-100 text-gray-500'}`}>
              Gemini生图桥接：{geminiBridgeOnline ? '在线（支持省额度水位线缓冲）' : '未连接（将自动降级本地知识卡片）'}
            </span>
          )}
          <div className="ml-auto flex flex-wrap items-center gap-2">
            {profileId !== null && (
              <button type="button" onClick={() => void removeCurrentProfile()} className="rounded-md px-2 py-1 text-xs text-red-500 hover:bg-red-50">
                删除当前预设
              </button>
            )}
            <input className="ios-input rounded-md px-2 py-1 text-xs" placeholder="另存为新预设名称" value={profileName} onChange={e => setProfileName(e.target.value)} />
            <button type="button" onClick={saveProfile} className="ios-btn-secondary flex items-center gap-1 rounded-md px-2 py-1 text-xs"><Save className="h-3.5 w-3.5" />保存预设</button>
          </div>
        </div>

        {showPrompts && (
          <div className="border-t border-gray-200 bg-amber-50/40 p-4 text-xs">
            <p className="mb-2 text-gray-600">
              留空即使用系统内置灵活默认模板；填写后将覆盖对应环节提示词（可点上方「保存预设」固化保存为多套方案）。
            </p>
            <div className="grid gap-3 md:grid-cols-3">
              <label className="block">
                <span className="font-semibold text-gray-700">自定义标题改写 Prompt（占位符：{'{raw_title}'}）</span>
                <textarea rows={3} className="ios-input mt-1 w-full rounded-md px-2.5 py-1.5 text-xs" value={pipeline.title_prompt_template || ''} onChange={e => setPipeline({ ...pipeline, title_prompt_template: e.target.value || null })} placeholder="留空使用默认自然搜索标题模板" />
              </label>
              <label className="block">
                <span className="font-semibold text-gray-700">自定义详情文案 Prompt（占位符：{'{title}'}, {'{extra}'}）</span>
                <textarea rows={3} className="ios-input mt-1 w-full rounded-md px-2.5 py-1.5 text-xs" value={pipeline.description_prompt_template || ''} onChange={e => setPipeline({ ...pipeline, description_prompt_template: e.target.value || null })} placeholder="留空使用默认个人卖家详情模板" />
              </label>
              <label className="block">
                <span className="font-semibold text-indigo-700">自定义 Gemini 生图 Prompt（占位符：{'{title}'}, {'{subtitle}'}, {'{bullets}'}）</span>
                <textarea rows={3} className="ios-input mt-1 w-full rounded-md px-2.5 py-1.5 text-xs" value={pipeline.cover_prompt_template || ''} onChange={e => setPipeline({ ...pipeline, cover_prompt_template: e.target.value || null })} placeholder="留空使用内置松弛多风格提示词（便签风 / 温暖插画卡自由发挥）" />
              </label>
            </div>
          </div>
        )}

        {showWordlist && (
          <div className="border-t border-gray-200 bg-gray-50/60 p-4 text-xs">
            <div className="grid gap-3 md:grid-cols-3">
              <label className="block">
                <span className="font-semibold text-red-700">新增红线词（逗号分隔，strict 模式直接拦截）</span>
                <textarea rows={3} className="ios-input mt-1 w-full rounded-md px-2.5 py-1.5 text-xs" value={customRed} onChange={e => setCustomRed(e.target.value)} placeholder="如：内部渠道, 代拍" />
              </label>
              <label className="block">
                <span className="font-semibold text-amber-700">新增黄线词（逗号分隔，可自动脱敏）</span>
                <textarea rows={3} className="ios-input mt-1 w-full rounded-md px-2.5 py-1.5 text-xs" value={customYellow} onChange={e => setCustomYellow(e.target.value)} placeholder="如：包过, 速成" />
              </label>
              <label className="block">
                <span className="font-semibold text-gray-700">同义安全替换词典（每行 敏感词=替换词）</span>
                <textarea rows={3} className="ios-input mt-1 w-full rounded-md px-2.5 py-1.5 text-xs" value={customRep} onChange={e => setCustomRep(e.target.value)} placeholder={'速成=入门\n包过='} />
              </label>
            </div>
            <div className="mt-3 flex justify-end">
              <button type="button" onClick={() => void handleSaveWordlist()} className="ios-btn-primary rounded-md px-3 py-1.5 text-xs">保存词库配置</button>
            </div>
          </div>
        )}
      </section>

      <section className="section-panel">
        <SectionHeader
          title={`待发预设商品池（待发 ${readyCount}${draftCount ? ` · 待补全 ${draftCount}` : ''}${preparingCount ? ` · 生成中 ${preparingCount}` : ''} · Gemini海报就绪 ${geminiReadyCount}/${s.gemini_cover_buffer ?? 8}${geminiPendingCount ? ` · 排队待升级 ${geminiPendingCount}` : ''} · 已上架 ${publishedCount}）`}
          description="批量上传商品后，系统立即预生成全部标题与文案；若启用 Gemini 海报封面，仅维持缓冲水位线数量提前生图，每天发掉几件再慢速补几张，省额度且断连自动降级不卡壳。"
          icon={Rocket}
          actions={(
            <div className="flex items-center gap-2">
              <button
                type="button"
                onClick={() => void loadCatalog(cookieId)}
                className="ios-btn-secondary flex items-center gap-1 rounded-md px-2.5 py-2 text-xs"
              >
                <RefreshCw className={`h-3.5 w-3.5 ${hasPreparing ? 'animate-spin' : ''}`} />刷新池状态
              </button>
              <button
                type="button"
                onClick={() => setShowImportModal(true)}
                className="ios-btn-primary flex items-center gap-1.5 rounded-md px-3 py-2 text-sm"
              >
                <FileUp className="h-4 w-4" />批量上传入池
              </button>
            </div>
          )}
        />
        <div className="max-h-[560px] divide-y divide-gray-200 overflow-y-auto">
          {catalog.length === 0 && (
            <div className="p-6 text-center text-sm text-gray-500">
              待发商品池为空。点击右上角「批量上传入池」，系统将自动批量生成标题、描述与封面图并存入池中，按每日配额定时上架。
            </div>
          )}
          {catalog.map(e => (
            <div key={e.id} className="flex flex-wrap items-center justify-between gap-2 px-4 py-3 text-sm">
              <div className="min-w-0 flex-1">
                <div className="flex flex-wrap items-center gap-2">
                  <span className="font-semibold text-gray-900">{e.prepared_title || e.raw_title}</span>
                  <span className={`rounded px-1.5 py-0.5 text-xs ${LEVEL_STYLE[e.compliance_level]}`}>{LEVEL_TEXT[e.compliance_level]}</span>
                  <span className={`rounded px-1.5 py-0.5 text-xs ${
                    e.status === 'preparing' || e.status === 'preparing_draft' ? 'bg-amber-50 text-amber-700' :
                    e.status === 'draft' ? 'bg-orange-100 text-orange-800 font-medium' :
                    e.status === 'ready' ? 'bg-emerald-50 text-emerald-700' :
                    e.status === 'published' ? 'bg-gray-100 text-gray-600' : 'bg-red-50 text-red-600'
                  }`}>
                    {STATUS_TEXT[e.status] || e.status}
                  </span>
                  <span className="text-xs font-medium text-gray-600">¥{e.price}</span>
                  {e.prepared_title && (
                    <span className="inline-flex items-center gap-0.5 rounded bg-emerald-50 px-1.5 py-0.5 text-xs text-emerald-700">
                      <CheckCircle2 className="h-3 w-3" />文案已预制
                    </span>
                  )}
                  {e.has_prepared_cover && (
                    <span className={`inline-flex items-center gap-0.5 rounded px-1.5 py-0.5 text-xs ${
                      e.cover_source === 'gemini_ready' ? 'bg-indigo-50 text-indigo-700 font-medium' :
                      e.cover_source === 'gemini_pending' ? 'bg-amber-50 text-amber-700' :
                      'bg-purple-50 text-purple-700'
                    }`}>
                      <ImageIcon className="h-3 w-3" />
                      {e.cover_source === 'gemini_ready' ? 'Gemini海报已就绪' :
                       e.cover_source === 'gemini_pending' ? '卡片兜底·排期自动升Gemini' : '封面已生成'}
                    </span>
                  )}
                  {e.delivery_content && <span className="rounded bg-blue-50 px-1.5 py-0.5 text-xs text-blue-700">含自动发货网盘</span>}
                {e.item_id && deliveryStatuses[e.item_id] && <span className={`rounded px-1.5 py-0.5 text-xs ${deliveryStatuses[e.item_id] === 'dead' ? 'bg-red-50 text-red-700' : deliveryStatuses[e.item_id] === 'alive' ? 'bg-emerald-50 text-emerald-700' : 'bg-gray-100 text-gray-600'}`}>网盘 {deliveryStatuses[e.item_id]}</span>}
                </div>
                {e.prepared_title && e.prepared_title !== e.raw_title && (
                  <p className="mt-0.5 truncate text-xs text-gray-400">原始名称：{e.raw_title}</p>
                )}
                {e.prepared_description && (
                  <p className="mt-0.5 line-clamp-1 text-xs text-gray-500">{e.prepared_description}</p>
                )}
                {e.error && <p className="mt-0.5 text-xs text-red-500">{e.error}</p>}
                {e.item_id && <p className="mt-0.5 text-xs text-gray-400">线上商品 ID: {e.item_id}</p>}
              </div>
              <div className="flex items-center gap-1.5">
                {(e.status === 'preparing' || e.status === 'preparing_draft') && (
                  <span className="flex items-center gap-1 text-xs text-amber-700">
                    <Loader2 className="h-3.5 w-3.5 animate-spin" />生成中
                  </span>
                )}
                {(e.status === 'draft' || e.status === 'ready' || e.status === 'failed') && (
                  <>
                    <button
                      type="button"
                      disabled={busyId === e.id}
                      onClick={() => openEditModal(e)}
                      className={`flex items-center gap-1 rounded-md px-2.5 py-1.5 text-xs ${
                        e.status === 'draft' ? 'bg-orange-500 text-white hover:bg-orange-600 font-medium' : 'ios-btn-secondary'
                      }`}
                    >
                      <Pencil className="h-3.5 w-3.5" />
                      {e.status === 'draft' ? '补全资料' : '编辑'}
                    </button>
                    <button type="button" disabled={busyId === e.id} onClick={() => void handleViewPrepared(e)} className="ios-btn-secondary flex items-center gap-1 rounded-md px-2.5 py-1.5 text-xs">
                      {busyId === e.id ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Eye className="h-3.5 w-3.5" />}
                      {e.prepared_title ? '查看图文' : '生成图文'}
                    </button>
                    <button type="button" disabled={busyId === e.id} onClick={() => void handleRegenerate(e)} className="ios-btn-secondary flex items-center gap-1 rounded-md px-2 py-1.5 text-xs" title="按顶部当前开关重新生成">
                      <RefreshCw className="h-3.5 w-3.5" />重生成
                    </button>
                    <button type="button" disabled={busyId === e.id} onClick={() => void handlePublish(e)} className="ios-btn-primary flex items-center gap-1 rounded-md px-2.5 py-1.5 text-xs">
                      <Rocket className="h-3.5 w-3.5" />立即上架
                    </button>
                  </>
                )}
                <button type="button" onClick={() => void handleDelete(e)} className="rounded-md p-2 text-red-500 hover:bg-red-50" aria-label="删除"><Trash2 className="h-4 w-4" /></button>
              </div>
            </div>
          ))}
        </div>
      </section>

      {preview && createPortal(
        <div className="modal-overlay" onClick={() => setPreview(null)}>
          <div className="modal-container" onClick={e => e.stopPropagation()}>
            <div className="modal-header flex items-center justify-between gap-4">
              <div className="flex items-center gap-2">
                <h3 className="text-base font-bold text-gray-900">预制图文预览（条目 #{preview.id}）</h3>
                <span className={`rounded px-1.5 py-0.5 text-xs ${LEVEL_STYLE[preview.level]}`}>{LEVEL_TEXT[preview.level]}</span>
              </div>
              <button type="button" onClick={() => setPreview(null)} className="rounded p-1.5 text-gray-500 hover:bg-gray-100" aria-label="关闭预览">
                <X className="h-5 w-5" />
              </button>
            </div>
            <div className="modal-body space-y-3 text-sm">
              <div className="flex flex-col gap-4 sm:flex-row">
                {preview.cover ? (
                  <img
                    alt="封面预览"
                    className="h-56 w-56 shrink-0 rounded-lg border border-gray-200 object-cover shadow-sm"
                    src={`data:image/jpeg;base64,${preview.cover}`}
                  />
                ) : (
                  <div className="flex h-56 w-56 shrink-0 items-center justify-center rounded-lg border border-dashed border-gray-300 bg-gray-50 text-xs text-gray-400">
                    暂无预制封面图
                  </div>
                )}
                <div className="min-w-0 flex-1 space-y-2">
                  <p className="text-base font-bold text-gray-900">{preview.title}</p>
                  <p className="whitespace-pre-wrap leading-relaxed text-gray-600">{preview.desc || '（暂无详情文案）'}</p>
                  {preview.warnings.map((w, i) => <p key={i} className="text-xs text-amber-700">{w}</p>)}
                </div>
              </div>
            </div>
            <div className="modal-footer flex justify-end">
              <button type="button" className="ios-btn-primary rounded-md px-4 py-2 text-sm" onClick={() => setPreview(null)}>关闭</button>
            </div>
          </div>
        </div>,
        document.body,
      )}

      <section className="section-panel">
        <SectionHeader
          title="每日定时限额错峰上架调度器（全自动后台运行）"
          description="开启「自动铺货」并保存后，后台调度器会在允许时间窗内按每日配额与随机抖动间隔，自动从上方待发池取出已预制好的商品发布上架并绑定网盘发货。"
          icon={CalendarClock}
        />
        {!cookieId ? <p className="p-4 text-sm text-gray-500">请先选择账号</p> : (
          <div className="space-y-3 p-4">
            <div className="grid gap-3 md:grid-cols-4 xl:grid-cols-7">
              <SelectField label="自动铺货总开关" value={s.enabled ? '1' : '0'} onChange={v => patchSched({ enabled: v === '1' })} options={[['0', '关闭'], ['1', '开启（每日自动上架）']]} />
              <label className="block"><span className="field-label">每日上架限额(件)</span>
                <input type="number" min={1} max={20} className="ios-input w-full rounded-md px-3 py-2 text-sm" value={s.daily_quota} onChange={e => patchSched({ daily_quota: Number(e.target.value) })} /></label>
              <label className="block"><span className="field-label">每日开始时间</span>
                <input type="time" className="ios-input w-full rounded-md px-3 py-2 text-sm" value={s.window_start} onChange={e => patchSched({ window_start: e.target.value })} /></label>
              <label className="block"><span className="field-label">每日结束时间</span>
                <input type="time" className="ios-input w-full rounded-md px-3 py-2 text-sm" value={s.window_end} onChange={e => patchSched({ window_end: e.target.value })} /></label>
              <label className="block"><span className="field-label">最小错峰间隔(分钟)</span>
                <input type="number" min={1} className="ios-input w-full rounded-md px-3 py-2 text-sm" value={s.min_gap_minutes} onChange={e => patchSched({ min_gap_minutes: Number(e.target.value) })} /></label>
              <SelectField label="出库优先级" value={s.prioritize_low_price ? '1' : '0'} onChange={v => patchSched({ prioritize_low_price: v === '1' })} options={[['0', '按入池先后顺序'], ['1', '低价引流款优先破零']]} />
              <SelectField label="未预制条目兜底预设" value={String(s.profile_id ?? '')} onChange={v => patchSched({ profile_id: v ? Number(v) : null })}
                options={[['', '原样直通'], ...profiles.map(p => [String(p.id), p.name] as [string, string])]} />
            </div>
            <div className="grid gap-3 md:grid-cols-3 xl:grid-cols-9">
              <SelectField label="黄金时段自动擦亮" value={s.polish_enabled ? '1' : '0'} onChange={v => patchSched({ polish_enabled: v === '1' })} options={[['0', '关闭'], ['1', '开启（09:00重置后定点擦亮）']]} />
              <label className="block xl:col-span-2"><span className="field-label">每日擦亮时点(逗号分隔)</span>
                <input type="text" className="ios-input w-full rounded-md px-3 py-2 text-sm" placeholder="09:15,12:30,19:30" value={s.polish_times ?? '09:15,12:30,19:30'} onChange={e => patchSched({ polish_times: e.target.value })} /></label>
              <SelectField label="后台自动补Gemini图" value={s.gemini_auto_replenish ? '1' : '0'} onChange={v => patchSched({ gemini_auto_replenish: v === '1' })} options={[['0', '关闭（仅手动生图）'], ['1', '开启（时间窗慢速补图）']]} />
              <label className="block"><span className="field-label">Gemini缓冲水位(件)</span>
                <input type="number" min={0} max={50} className="ios-input w-full rounded-md px-3 py-2 text-sm" value={s.gemini_cover_buffer ?? 8} onChange={e => patchSched({ gemini_cover_buffer: Number(e.target.value) })} /></label>
              <label className="block"><span className="field-label">生图最小间隔(分钟)</span>
                <input type="number" min={5} max={240} className="ios-input w-full rounded-md px-3 py-2 text-sm" value={s.gemini_min_interval_minutes ?? 15} onChange={e => patchSched({ gemini_min_interval_minutes: Number(e.target.value) })} /></label>
              <SelectField label="滞销保鲜" value={s.stale_enabled ? '1' : '0'} onChange={v => patchSched({ stale_enabled: v === '1' })} options={[['0', '关闭'], ['1', '开启']]} />
              <label className="block"><span className="field-label">上架满(天)</span>
                <input type="number" min={1} className="ios-input w-full rounded-md px-3 py-2 text-sm" value={s.stale_days} onChange={e => patchSched({ stale_days: Number(e.target.value) })} /></label>
              <SelectField label="处理方式" value={s.stale_action} onChange={v => patchSched({ stale_action: v as any })}
                options={[['downshelf', '仅自动下架'], ['downshelf_reshelf', '下架后重新上架'], ['reshelf_retitled', '下架微调标题后重上架']]} />
            </div>
            <div className="grid gap-3 rounded-lg border border-gray-100 bg-gray-50 p-3 md:grid-cols-3">
              <SelectField label="商品指标与新品体检" value={s.metrics_enabled ? '1' : '0'} onChange={v => patchSched({ metrics_enabled: v === '1' })} options={[["0", "关闭"], ["1", "开启定时巡检"]]} />
              <label className="block"><span className="field-label">指标巡检时点</span><input className="ios-input w-full rounded-md px-3 py-2 text-sm" value={s.metrics_refresh_times ?? '13:00,21:30'} onChange={e => patchSched({ metrics_refresh_times: e.target.value })} /></label>
              <SelectField label="新发 -9 自动下架" value={s.auto_downshelf_audit_blocked ? '1' : '0'} onChange={v => patchSched({ auto_downshelf_audit_blocked: v === '1' })} options={[["0", "关闭"], ["1", "90分钟后止损"]]} />
              <SelectField label="网盘链接定时巡检" value={s.delivery_link_check_enabled ? '1' : '0'} onChange={v => patchSched({ delivery_link_check_enabled: v === '1' })} options={[["0", "关闭"], ["1", "开启"]]} />
              <label className="block"><span className="field-label">巡检间隔(小时)</span><input type="number" min={12} className="ios-input w-full rounded-md px-3 py-2 text-sm" value={s.delivery_link_check_interval_hours ?? 24} onChange={e => patchSched({ delivery_link_check_interval_hours: Number(e.target.value) })} /></label>
              <SelectField label="死链自动下架" value={s.auto_downshelf_dead_link ? '1' : '0'} onChange={v => patchSched({ auto_downshelf_dead_link: v === '1' })} options={[["0", "关闭"], ["1", "仅明确死链下架"]]} />
              <SelectField label="运维主动告警" value={s.ops_alerts_enabled ? '1' : '0'} onChange={v => patchSched({ ops_alerts_enabled: v === '1' })} options={[["0", "关闭"], ["1", "发送到已启用渠道"]]} />
            </div>
            <div className="grid gap-3 rounded-lg border border-amber-100 bg-amber-50/40 p-3 md:grid-cols-6">
              <SelectField label="询单未拍温和跟进" value={s.followup_enabled ? '1' : '0'} onChange={v => patchSched({ followup_enabled: v === '1' })} options={[["0", "关闭"], ["1", "开启（7天仅限1次）"]]} />
              <label className="block"><span className="field-label">咨询满(分钟)跟进</span><input type="number" min={5} max={180} className="ios-input w-full rounded-md px-3 py-2 text-sm" value={s.followup_delay_minutes ?? 20} onChange={e => patchSched({ followup_delay_minutes: Number(e.target.value) })} /></label>
              <label className="block"><span className="field-label">免打扰开始</span><input type="time" className="ios-input w-full rounded-md px-3 py-2 text-sm" value={s.followup_window_start ?? '09:00'} onChange={e => patchSched({ followup_window_start: e.target.value })} /></label>
              <label className="block"><span className="field-label">免打扰结束</span><input type="time" className="ios-input w-full rounded-md px-3 py-2 text-sm" value={s.followup_window_end ?? '22:30'} onChange={e => patchSched({ followup_window_end: e.target.value })} /></label>
              <label className="block md:col-span-2"><span className="field-label">自定义温和跟进话术（留空用默认，支持 {'{item_title}'}）</span><input type="text" className="ios-input w-full rounded-md px-3 py-2 text-sm" placeholder="亲，您刚咨询的资料附完整说明，拍下24h秒发网盘~" value={s.followup_template ?? ''} onChange={e => patchSched({ followup_template: e.target.value })} /></label>
            </div>
            <div className="grid gap-3 rounded-lg border border-emerald-100 bg-emerald-50/40 p-3 md:grid-cols-3">
              <SelectField label="售出后自动补发同款" value={s.auto_republish_enabled ? '1' : '0'} onChange={v => patchSched({ auto_republish_enabled: v === '1' })} options={[["0", "关闭"], ["1", "开启（自动续绑发货规则）"]]} />
              <label className="block"><span className="field-label">成交满(分钟)后补发</span><input type="number" min={0} max={1440} className="ios-input w-full rounded-md px-3 py-2 text-sm" value={s.auto_republish_delay_minutes ?? 5} onChange={e => patchSched({ auto_republish_delay_minutes: Number(e.target.value) })} /></label>
              <label className="block"><span className="field-label">每日最多补发(件)</span><input type="number" min={1} max={50} className="ios-input w-full rounded-md px-3 py-2 text-sm" value={s.auto_republish_daily_limit ?? 10} onChange={e => patchSched({ auto_republish_daily_limit: Number(e.target.value) })} /></label>
            </div>
            <div className="flex flex-wrap items-center gap-2">
              <button type="button" className="ios-btn-primary rounded-md px-4 py-2 text-sm" onClick={async () => { await saveShelfScheduler(cookieId, s); notify('调度配置已保存生效', 'success'); await loadSched(); }}>保存调度配置</button>
              <button type="button" className="ios-btn-secondary rounded-md px-4 py-2 text-sm" onClick={async () => { const r = await runShelfSchedulerTick(); notify(`已触发一次调度巡检：${JSON.stringify(r.report).slice(0, 120)}`, 'info'); await Promise.all([loadCatalog(), loadSched()]); }}>立即触发一次巡检</button>
              <button type="button" className="ios-btn-secondary rounded-md px-4 py-2 text-sm" onClick={async () => { const { refreshItemMetrics } = await import('../services/api'); const result = await refreshItemMetrics(cookieId); notify(`指标更新完成：${result.report.checked} 件商品`, 'success'); }}>立即采集商品指标</button>
              <button type="button" className="ios-btn-secondary rounded-md px-4 py-2 text-sm" onClick={async () => { const r = await runFollowupCheck(cookieId, true); notify(`跟进试跑预览：当前符合条件的未拍询单会话 ${r.candidates} 个`, 'info'); }}>试跑跟进预览</button>
              <button type="button" className="ios-btn-secondary rounded-md px-4 py-2 text-sm" onClick={async () => { const r = await runRepublishCheck(cookieId, true); notify(`售出补发预览：待补发订单 ${r.candidates} 笔（今日已补发 ${r.done_today ?? 0}/${r.daily_limit ?? 10}）`, 'info'); }}>试跑补发预览</button>
              <button
                type="button"
                disabled={polishingNow}
                className="ios-btn-secondary flex items-center gap-1.5 rounded-md px-3.5 py-2 text-sm text-amber-800"
                onClick={async () => {
                  setPolishingNow(true);
                  try {
                    const r = await runSchedulerPolish(cookieId);
                    const p = r.polish || {};
                    notify(`在售擦亮完成：新擦亮 ${p.newly_polished ?? 0} 件，今日已擦亮 ${p.already_polished ?? 0} 件，失败 ${p.failed ?? 0} 件`, 'success');
                    await loadSched();
                  } catch (e: any) {
                    notify(e?.response?.data?.detail || '擦亮失败', 'error');
                  } finally {
                    setPolishingNow(false);
                  }
                }}
              >
                {polishingNow ? <Loader2 className="h-4 w-4 animate-spin" /> : <Sparkles className="h-4 w-4" />}
                立即擦亮在售商品
              </button>
              {curPolish?.at && (
                <span className="rounded bg-emerald-50 px-2 py-1 text-xs text-emerald-700">
                  最近擦亮 {curPolish.at}（新擦亮 {curPolish.newly_polished ?? 0} · 今日已擦亮 {curPolish.already_polished ?? 0} · 新发免擦 {curPolish.skipped_new ?? 0} · 失败 {curPolish.failed ?? 0}）
                </span>
              )}
              {schedLast.at && <span className="text-xs text-gray-400">上次后台巡检 {schedLast.at}</span>}
            </div>
          </div>
        )}
      </section>

      {editEntry && createPortal(
        <div className="modal-overlay" onClick={() => setEditEntry(null)}>
          <div className="modal-container" onClick={e => e.stopPropagation()}>
            <div className="modal-header flex items-center justify-between gap-4">
              <div>
                <h3 className="text-lg font-bold text-gray-900">补全 / 编辑复刻商品资料（条目 #{editEntry.id}）</h3>
                <p className="mt-1 text-xs text-gray-500">AI 已帮你生成原创标题、详情与封面；补齐网盘发货链接后点「保存并转入待发池」，调度器就会按配额自动上架。</p>
              </div>
              <button type="button" onClick={() => setEditEntry(null)} className="rounded p-2 text-gray-500 hover:bg-gray-100" aria-label="关闭">
                <X className="h-5 w-5" />
              </button>
            </div>
            <div className="modal-body space-y-3">
              <div className="grid gap-3 md:grid-cols-4">
                <label className="block md:col-span-3">
                  <span className="field-label">商品标题（≤30字搜索权重更佳）</span>
                  <input type="text" className="ios-input w-full rounded-md px-3 py-2 text-sm" value={editTitle} onChange={e => setEditTitle(e.target.value)} />
                </label>
                <label className="block">
                  <span className="field-label">售价（元）</span>
                  <input type="number" step="0.01" min="0.01" className="ios-input w-full rounded-md px-3 py-2 text-sm" value={editPrice} onChange={e => setEditPrice(e.target.value)} />
                </label>
              </div>
              <label className="block">
                <span className="field-label">商品详情文案</span>
                <textarea rows={4} className="ios-input w-full rounded-md px-3 py-2 text-sm" value={editDesc} onChange={e => setEditDesc(e.target.value)} />
              </label>
              <label className="block">
                <span className="field-label font-semibold text-orange-700">自动发货内容 / 网盘链接与提取码（拍下自动秒发）</span>
                <textarea
                  rows={3}
                  className="ios-input w-full rounded-md border-orange-200 px-3 py-2 text-sm"
                  placeholder="例如：百度网盘 https://pan.baidu.com/s/xxx 提取码 8888"
                  value={editDelivery}
                  onChange={e => setEditDelivery(e.target.value)}
                />
              </label>
            </div>
            <div className="modal-footer flex justify-end gap-2">
              <button type="button" onClick={() => setEditEntry(null)} className="ios-btn-secondary rounded-md px-4 py-2 text-sm">取消</button>
              <button type="button" disabled={savingEdit} onClick={() => void handleSaveEdit('draft')} className="ios-btn-secondary rounded-md px-4 py-2 text-sm">
                仅保存为草稿
              </button>
              <button type="button" disabled={savingEdit} onClick={() => void handleSaveEdit('ready')} className="ios-btn-primary flex items-center gap-1.5 rounded-md px-4 py-2 text-sm">
                {savingEdit ? <Loader2 className="h-4 w-4 animate-spin" /> : <Save className="h-4 w-4" />}
                保存并转入待发池（自动排期上架）
              </button>
            </div>
          </div>
        </div>,
        document.body,
      )}

      {showImportModal && createPortal(
        <div className="modal-overlay" onClick={() => setShowImportModal(false)}>
          <div className="modal-container" onClick={e => e.stopPropagation()}>
            <div className="modal-header flex items-center justify-between gap-4">
              <div>
                <h3 className="text-lg font-bold text-gray-900">批量上传商品并自动预生成入池</h3>
                <p className="mt-1 text-xs text-gray-500">支持竖线（|）或 CSV（,）分隔：原始标题 | 售价 | 网盘发货内容 | 可选图片URL。</p>
              </div>
              <button type="button" onClick={() => setShowImportModal(false)} className="rounded p-2 text-gray-500 hover:bg-gray-100" aria-label="关闭">
                <X className="h-5 w-5" />
              </button>
            </div>
            <div className="modal-body space-y-3">
              <div className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-amber-200 bg-amber-50/70 px-3 py-2 text-xs">
                <label className="flex cursor-pointer items-center gap-2 font-semibold text-gray-800">
                  <input
                    type="checkbox"
                    className="h-4 w-4 accent-amber-500"
                    checked={autoPrepareOnImport}
                    onChange={e => setAutoPrepareOnImport(e.target.checked)}
                  />
                  导入后立即在后台按当前流水线开关自动生成标题、描述与封面图并固化到待发池
                </label>
                {pipeline.title_mode === 'raw' && pipeline.cover_mode === 'provided' && (
                  <button type="button" onClick={switchToAiPreset} className="font-semibold text-amber-800 underline">
                    当前为原样直通，点此切换为「AI全自动生成标题+详情+封面卡片」
                  </button>
                )}
              </div>
              <label className="flex cursor-pointer items-center gap-2 rounded-md border border-gray-200 px-3 py-2 text-xs text-gray-700">
                <input type="checkbox" checked={checkLinksOnImport} onChange={e => setCheckLinksOnImport(e.target.checked)} />
                入池时免登录预检网盘链接（验证码或不确定结果不会自动下架）
              </label>
              <textarea
                className="ios-input h-44 w-full rounded-md px-3 py-2 text-sm"
                value={importText}
                onChange={e => setImportText(e.target.value)}
                placeholder={'小学生练字字帖在线排版生成工具 | 9.9 | 百度网盘 https://pan.baidu.com/s/xxx 提取码 8888\n垃圾分类识别小程序前端练习参考 | 6.8 | 夸克网盘 https://pan.quark.cn/s/xxx'}
              />
              {parsed.length > 0 && (
                <div className="max-h-40 overflow-y-auto rounded-md border border-gray-200 bg-gray-50 p-2.5">
                  <div className="mb-1.5 text-xs font-semibold text-gray-600">实时合规预检（共 {parsed.length} 条）：</div>
                  <div className="flex flex-wrap gap-1.5">
                    {parsed.map((p, i) => (
                      <span key={i} className={`rounded px-2 py-0.5 text-xs ${LEVEL_STYLE[p.level]}`} title={`${p.raw_title} (¥${p.price})`}>
                        {LEVEL_TEXT[p.level]} · {p.raw_title.slice(0, 16) || '(空)'}
                      </span>
                    ))}
                  </div>
                </div>
              )}
            </div>
            <div className="modal-footer flex justify-end gap-2">
              <button type="button" onClick={() => setShowImportModal(false)} className="ios-btn-secondary rounded-md px-4 py-2 text-sm">取消</button>
              <button type="button" onClick={handleImport} disabled={importing || parsed.length === 0} className="ios-btn-primary flex items-center gap-2 rounded-md px-4 py-2 text-sm disabled:opacity-50">
                {importing ? <Loader2 className="h-4 w-4 animate-spin" /> : <FileUp className="h-4 w-4" />}
                {autoPrepareOnImport ? `提交 ${parsed.length} 条并自动生成入池` : `原样导入 ${parsed.length} 条`}
              </button>
            </div>
          </div>
        </div>,
        document.body,
      )}
    </div>
  );
};

export default PublishCenter;
