import React, { useEffect, useState } from 'react';
import { createPortal } from 'react-dom';
import { Check, CopyPlus, Download, ExternalLink, Flame, Loader2, Radar, Search, X, Zap } from 'lucide-react';
import {
  PipelineConfig,
  PublishProfile,
  RadarCategory,
  RadarItem,
  cloneRadarItem,
  exportRadarExcel,
  getAccountDetails,
  getPublishProfiles,
  getRadarCategories,
  searchRadarItems,
} from '../services/api';
import { AccountDetail } from '../types';
import { notify } from '../services/feedback';
import { SectionHeader } from './ui';

interface Props {
  cookieId?: string;
  profileId?: number | null;
  pipeline?: PipelineConfig;
  onCloned?: () => void;
}

const LEVEL_BADGE: Record<string, string> = {
  GREEN: 'bg-emerald-50 text-emerald-700',
  YELLOW: 'bg-amber-50 text-amber-700',
  RED: 'bg-red-50 text-red-700',
};
const LEVEL_LABEL: Record<string, string> = {
  GREEN: '绿·可做同款',
  YELLOW: '黄·自动脱敏',
  RED: '红·高危违禁',
};

const XianyuRadarPanel: React.FC<Props> = ({ cookieId: propCookieId, profileId: propProfileId, pipeline, onCloned }) => {
  const [accounts, setAccounts] = useState<AccountDetail[]>([]);
  const [localCookieId, setLocalCookieId] = useState(propCookieId || '');
  const [profiles, setProfiles] = useState<PublishProfile[]>([]);
  const [localProfileId, setLocalProfileId] = useState<number | null>(propProfileId ?? null);
  const [categories, setCategories] = useState<RadarCategory[]>([]);
  const [category, setCategory] = useState('digital_docs');
  const [keyword, setKeyword] = useState('');
  const [minWant, setMinWant] = useState(10);
  const [sortBy, setSortBy] = useState<'want_desc' | 'hot_score' | 'price_asc' | 'newest'>('want_desc');
  const [loading, setLoading] = useState(false);
  const [items, setItems] = useState<RadarItem[]>([]);
  const [lastQuery, setLastQuery] = useState('');

  const [cloneTarget, setCloneTarget] = useState<RadarItem | null>(null);
  const [cloneTitle, setCloneTitle] = useState('');
  const [clonePrice, setClonePrice] = useState('1.99');
  const [cloneDelivery, setCloneDelivery] = useState('');
  const [cloning, setCloning] = useState(false);
  const [quickCloningId, setQuickCloningId] = useState<string | null>(null);
  const [quickClonedIds, setQuickClonedIds] = useState<Record<string, boolean>>({});
  const [exporting, setExporting] = useState(false);

  const cookieId = propCookieId || localCookieId;
  const profileId = propProfileId !== undefined ? propProfileId : localProfileId;

  useEffect(() => {
    getRadarCategories()
      .then(res => setCategories(res.categories || []))
      .catch(() => {});
    if (!propCookieId) {
      getAccountDetails()
        .then(accs => {
          setAccounts(accs);
          if (accs[0]?.id) setLocalCookieId(accs[0].id);
        })
        .catch(() => {});
    }
    if (propProfileId === undefined) {
      getPublishProfiles()
        .then(res => {
          const list = res.profiles || [];
          setProfiles(list);
          const gem = list.find(p => p.config?.cover_mode === 'gemini_raw') || list[0];
          if (gem) setLocalProfileId(gem.id);
        })
        .catch(() => {});
    }
  }, [propCookieId, propProfileId]);

  const handleSearch = async () => {
    if (!cookieId) {
      notify('请先在顶部选择已登录的闲鱼账号', 'error');
      return;
    }
    setLoading(true);
    try {
      const res = await searchRadarItems({
        cookie_id: cookieId,
        keyword: keyword.trim(),
        category,
        pages: 2,
        min_want: Number(minWant) || 0,
        sort_by: sortBy,
      });
      if (!res.success) {
        notify(res.message || '雷达扫描失败', 'error');
        return;
      }
      setItems(res.items || []);
      setLastQuery(res.query_keyword || keyword);
      notify(`雷达扫描完成：命中 ${(res.items || []).length} 个爆款参考商品`, 'success');
    } catch (e: any) {
      notify(e?.message || '雷达扫描失败', 'error');
    } finally {
      setLoading(false);
    }
  };

  const openCloneModal = (item: RadarItem) => {
    setCloneTarget(item);
    setCloneTitle(item.title.slice(0, 60));
    setClonePrice(String(Math.max(0.99, item.price || 1.99)));
    setCloneDelivery('');
  };

  const handleQuickClone = async (item: RadarItem) => {
    if (!cookieId) return;
    setQuickCloningId(item.item_id);
    try {
      const suggestedPrice = Math.max(0.99, Number((item.price || 1.99).toFixed(2)));
      const res = await cloneRadarItem({
        cookie_id: cookieId,
        source_item_id: item.item_id,
        source_title: item.title.slice(0, 80),
        price: suggestedPrice,
        delivery_content: '',
        profile_id: profileId,
        pipeline,
        auto_prepare: true,
        quick_clone: true,
      });
      if (!res.success) {
        notify(res.message || '一键做爆款失败', 'error');
        return;
      }
      const st = res.entry?.status;
      if (st === 'blocked') {
        notify('该商品触发红线违禁词，已自动拦截保护账号', 'warning');
      } else {
        setQuickClonedIds(prev => ({ ...prev, [item.item_id]: true }));
        notify('已一键复刻爆款！后台正在自动改写原创标题、详情与封面，完成后停在「待补全」等你填网盘链接', 'success');
      }
      onCloned?.();
    } finally {
      setQuickCloningId(null);
    }
  };

  const handleCloneSubmit = async () => {
    if (!cloneTarget || !cookieId) return;
    const priceNum = Number(clonePrice);
    if (!cloneTitle.trim() || !Number.isFinite(priceNum) || priceNum <= 0) {
      notify('请填写有效的参考标题与售价', 'error');
      return;
    }
    setCloning(true);
    try {
      const res = await cloneRadarItem({
        cookie_id: cookieId,
        source_item_id: cloneTarget.item_id,
        source_title: cloneTitle.trim(),
        price: priceNum,
        delivery_content: cloneDelivery.trim(),
        profile_id: profileId,
        pipeline,
        auto_prepare: true,
      });
      if (!res.success) {
        notify(res.message || '做同款入池失败', 'error');
        return;
      }
      const st = res.entry?.status;
      notify(
        st === 'blocked'
          ? '该选题触发红线违禁词，已自动拦截以保护账号安全'
          : '已加入待发池，后台正在按当前流水线生成原创标题、详情与封面图！',
        st === 'blocked' ? 'warning' : 'success',
      );
      setCloneTarget(null);
      onCloned?.();
    } finally {
      setCloning(false);
    }
  };

  return (
    <section className="section-panel">
      <SectionHeader
        title="闲鱼爆款雷达（按分类 / 关键词挖掘高想要商品 · 一键做同款）"
        description="实时扫描闲鱼搜索榜中的高「想要数」商品并做合规预检；选中爆款点击「做同款入池」，系统将自动改写为原创标题、文案与封面图加入待发池，绝不盗用竞品原图。"
        icon={Radar}
      />
      <div className="space-y-3 p-4">
        {!propCookieId && (
          <div className="grid gap-3 md:grid-cols-2">
            <label className="block">
              <span className="field-label">扫描与入池账号</span>
              <select
                className="ios-input w-full rounded-md px-3 py-2 text-sm"
                value={localCookieId}
                onChange={e => setLocalCookieId(e.target.value)}
              >
                {accounts.map(a => (
                  <option key={a.id} value={a.id}>{a.nickname || a.remark || a.id}</option>
                ))}
              </select>
            </label>
            <label className="block">
              <span className="field-label">做同款默认生成预设</span>
              <select
                className="ios-input w-full rounded-md px-3 py-2 text-sm"
                value={String(localProfileId ?? '')}
                onChange={e => setLocalProfileId(e.target.value ? Number(e.target.value) : null)}
              >
                {profiles.map(p => (
                  <option key={p.id} value={p.id}>{p.name}</option>
                ))}
              </select>
            </label>
          </div>
        )}
        <div className="grid gap-3 md:grid-cols-6">
          <label className="block">
            <span className="field-label">赛道分类</span>
            <select
              className="ios-input w-full rounded-md px-3 py-2 text-sm"
              value={category}
              onChange={e => setCategory(e.target.value)}
            >
              {(categories.length > 0
                ? categories
                : [{ id: 'digital_docs', name: '电子资料 / 学习笔记', default_keyword: '', keyword_suffix: '' }]
              ).map(c => (
                <option key={c.id} value={c.id}>{c.name}</option>
              ))}
            </select>
          </label>
          <label className="block md:col-span-2">
            <span className="field-label">搜索关键词（留空则按分类默认热词扫描）</span>
            <input
              type="text"
              className="ios-input w-full rounded-md px-3 py-2 text-sm"
              placeholder="如：小程序源码 / 练字字帖 / 剪辑教程 / PPT模板"
              value={keyword}
              onChange={e => setKeyword(e.target.value)}
              onKeyDown={e => { if (e.key === 'Enter') void handleSearch(); }}
            />
          </label>
          <label className="block">
            <span className="field-label">最低想要数(过滤冷门)</span>
            <input
              type="number"
              min={0}
              className="ios-input w-full rounded-md px-3 py-2 text-sm"
              value={minWant}
              onChange={e => setMinWant(Number(e.target.value))}
            />
          </label>
          <label className="block">
            <span className="field-label">排序维度</span>
            <select
              className="ios-input w-full rounded-md px-3 py-2 text-sm"
              value={sortBy}
              onChange={e => setSortBy(e.target.value as any)}
            >
              <option value="want_desc">按想要数（大爆款优先）</option>
              <option value="hot_score">综合热度（近期起量优先）</option>
              <option value="price_asc">价格从低到高</option>
              <option value="newest">最新发布</option>
            </select>
          </label>
          <div className="flex items-end">
            <button
              type="button"
              disabled={loading || !cookieId}
              onClick={() => void handleSearch()}
              className="ios-btn-primary flex w-full items-center justify-center gap-1.5 rounded-md px-4 py-2 text-sm disabled:opacity-50"
            >
              {loading ? <Loader2 className="h-4 w-4 animate-spin" /> : <Search className="h-4 w-4" />}
              {loading ? '扫描中…' : '扫描爆款'}
            </button>
          </div>
        </div>

        {lastQuery && (
          <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-gray-500">
            <div>
              本次扫描词：<span className="font-semibold text-gray-800">{lastQuery}</span>，共筛出 <span className="font-semibold text-gray-800">{items.length}</span> 件商品
            </div>
            {items.length > 0 && (
              <button
                type="button"
                disabled={exporting}
                onClick={async () => {
                  setExporting(true);
                  try {
                    await exportRadarExcel(lastQuery, items);
                    notify(`已导出 ${items.length} 条爆款商品为 Excel（含在线资源地址与提取码回填列）`, 'success');
                  } catch (e: any) {
                    notify(e?.message || '导出 Excel 失败', 'error');
                  } finally {
                    setExporting(false);
                  }
                }}
                className="ios-btn-secondary flex items-center gap-1.5 rounded-md px-3 py-1.5 text-xs font-medium text-emerald-700"
              >
                {exporting ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Download className="h-3.5 w-3.5" />}
                {exporting ? '正在导出…' : '导出 Excel（.xlsx）'}
              </button>
            )}
          </div>
        )}

        {items.length > 0 && (
          <div className="grid gap-3 md:grid-cols-2 xl:grid-cols-3">
            {items.map(it => (
              <div key={it.item_id} className="flex gap-3 rounded-lg border border-gray-200 bg-white p-3 shadow-xs">
                {it.pic_url ? (
                  <img
                    src={it.pic_url}
                    alt={it.title}
                    className="h-20 w-20 shrink-0 rounded-md border border-gray-100 object-cover"
                    referrerPolicy="no-referrer"
                  />
                ) : (
                  <div className="flex h-20 w-20 shrink-0 items-center justify-center rounded-md bg-gray-100 text-xs text-gray-400">
                    无图
                  </div>
                )}
                <div className="flex min-w-0 flex-1 flex-col justify-between">
                  <div>
                    <p className="line-clamp-2 text-xs font-semibold text-gray-900" title={it.title}>
                      {it.title}
                    </p>
                    <div className="mt-1.5 flex flex-wrap items-center gap-1.5">
                      <span className="text-sm font-bold text-[#d92d20]">¥{it.price}</span>
                      <span className="inline-flex items-center gap-0.5 rounded bg-orange-50 px-1.5 py-0.5 text-xs font-semibold text-orange-700">
                        <Flame className="h-3 w-3" />{it.want_count}人想要
                      </span>
                      <span className={`rounded px-1.5 py-0.5 text-[11px] ${LEVEL_BADGE[it.compliance?.risk_level || 'GREEN']}`}>
                        {LEVEL_LABEL[it.compliance?.risk_level || 'GREEN']}
                      </span>
                    </div>
                  </div>
                  <div className="mt-2 flex items-center justify-between gap-2 text-[11px] text-gray-400">
                    <span className="truncate">{it.area || '未知地区'} · {it.seller_nick || '闲鱼卖家'}</span>
                    <div className="flex shrink-0 items-center gap-1.5">
                      <a
                        href={it.item_url}
                        target="_blank"
                        rel="noreferrer"
                        className="inline-flex items-center gap-0.5 rounded px-1.5 py-1 text-gray-500 hover:bg-gray-100"
                      >
                        原品<ExternalLink className="h-3 w-3" />
                      </a>
                      <button
                        type="button"
                        disabled={it.compliance?.risk_level === 'RED' || quickCloningId === it.item_id}
                        onClick={() => void handleQuickClone(it)}
                        className={`inline-flex items-center gap-1 rounded px-2 py-1 text-xs font-medium disabled:opacity-40 ${
                          quickClonedIds[it.item_id]
                            ? 'bg-emerald-50 text-emerald-700'
                            : 'ios-btn-primary'
                        }`}
                        title="零输入一键复刻：自动抓取爆款卖点生成原创标题、文案与新封面，生成后停在待补全等你填网盘"
                      >
                        {quickCloningId === it.item_id ? (
                          <Loader2 className="h-3 w-3 animate-spin" />
                        ) : quickClonedIds[it.item_id] ? (
                          <Check className="h-3 w-3" />
                        ) : (
                          <Zap className="h-3 w-3" />
                        )}
                        {quickClonedIds[it.item_id] ? '已复刻待补全' : '一键做爆款'}
                      </button>
                      <button
                        type="button"
                        disabled={it.compliance?.risk_level === 'RED'}
                        onClick={() => openCloneModal(it)}
                        className="ios-btn-secondary inline-flex items-center gap-0.5 rounded px-1.5 py-1 text-xs disabled:opacity-40"
                        title="立即填写售价和网盘后直接入待发池"
                      >
                        <CopyPlus className="h-3 w-3" />自定义
                      </button>
                    </div>
                  </div>
                </div>
              </div>
            ))}
          </div>
        )}
      </div>

      {cloneTarget && createPortal(
        <div className="modal-overlay" onClick={() => setCloneTarget(null)}>
          <div className="modal-container" onClick={e => e.stopPropagation()}>
            <div className="modal-header flex items-center justify-between">
              <div>
                <h3 className="text-base font-bold text-gray-900">一键做同款入池（自动原创改写 + 新封面）</h3>
                <p className="mt-0.5 text-xs text-gray-500">参考爆款：{cloneTarget.want_count} 人想要 · 原价 ¥{cloneTarget.price}</p>
              </div>
              <button type="button" onClick={() => setCloneTarget(null)} className="rounded p-1.5 text-gray-500 hover:bg-gray-100">
                <X className="h-4 w-4" />
              </button>
            </div>
            <div className="modal-body space-y-3">
              <label className="block">
                <span className="field-label">同款核心选题 / 原始标题</span>
                <input
                  type="text"
                  className="ios-input w-full rounded-md px-3 py-2 text-sm"
                  value={cloneTitle}
                  onChange={e => setCloneTitle(e.target.value)}
                />
              </label>
              <label className="block">
                <span className="field-label">我的定价（建议新号引流价 ¥0.99 ~ ¥1.99）</span>
                <input
                  type="number"
                  step="0.01"
                  min="0.01"
                  className="ios-input w-full rounded-md px-3 py-2 text-sm"
                  value={clonePrice}
                  onChange={e => setClonePrice(e.target.value)}
                />
              </label>
              <label className="block">
                <span className="field-label">自动发货网盘内容（可先留空，入池后补充）</span>
                <textarea
                  rows={3}
                  className="ios-input w-full rounded-md px-3 py-2 text-sm"
                  placeholder="百度网盘 https://pan.baidu.com/s/xxx 提取码 8888"
                  value={cloneDelivery}
                  onChange={e => setCloneDelivery(e.target.value)}
                />
              </label>
            </div>
            <div className="modal-footer flex justify-end gap-2">
              <button type="button" onClick={() => setCloneTarget(null)} className="ios-btn-secondary rounded-md px-4 py-2 text-sm">取消</button>
              <button
                type="button"
                disabled={cloning}
                onClick={() => void handleCloneSubmit()}
                className="ios-btn-primary flex items-center gap-1.5 rounded-md px-4 py-2 text-sm"
              >
                {cloning ? <Loader2 className="h-4 w-4 animate-spin" /> : <CopyPlus className="h-4 w-4" />}
                提交并自动生成原创图文入池
              </button>
            </div>
          </div>
        </div>,
        document.body,
      )}
    </section>
  );
};

export default XianyuRadarPanel;
