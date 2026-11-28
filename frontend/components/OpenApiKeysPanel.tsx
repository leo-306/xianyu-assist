import React, { useEffect, useState } from 'react';
import { Copy, ExternalLink, KeyRound, Loader2, Plus, Trash2 } from 'lucide-react';
import { createOpenApiKey, getOpenApiKeys, OpenApiKey, revokeOpenApiKey } from '../services/api';
import { confirmAction, notify } from '../services/feedback';
import { SectionHeader } from './ui';

const OpenApiKeysPanel: React.FC = () => {
  const [keys, setKeys] = useState<OpenApiKey[]>([]);
  const [name, setName] = useState('');
  const [loading, setLoading] = useState(true);
  const [creating, setCreating] = useState(false);
  // 明文密钥只在创建时返回一次，关闭后无法再次查看
  const [newKey, setNewKey] = useState('');

  const load = async () => {
    try {
      const res = await getOpenApiKeys();
      setKeys(res.keys || []);
    } catch {
      notify('加载 API Key 失败（需要管理员权限）', 'error');
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => { void load(); }, []);

  const handleCreate = async () => {
    if (!name.trim()) { notify('请填写密钥名称', 'error'); return; }
    setCreating(true);
    try {
      const res = await createOpenApiKey(name.trim());
      setNewKey(res.api_key);
      setName('');
      await load();
    } catch {
      notify('生成失败', 'error');
    } finally {
      setCreating(false);
    }
  };

  const handleRevoke = async (key: OpenApiKey) => {
    if (!await confirmAction(`吊销后使用「${key.name}」的外部调用将立即失效，确定吗？`, { title: '吊销 API Key', confirmLabel: '吊销', danger: true })) return;
    await revokeOpenApiKey(key.id);
    await load();
  };

  const copy = async (text: string) => {
    try { await navigator.clipboard.writeText(text); notify('已复制', 'success'); } catch { notify('复制失败，请手动选择复制', 'error'); }
  };

  const base = typeof window !== 'undefined' ? window.location.origin : 'http://localhost:8080';
  const curlExample = `curl -X POST ${base}/api/v1/open/items \\
  -H "X-API-Key: ${newKey || 'xyb_sk_你的密钥'}" -H "Content-Type: application/json" \\
  -d '{"cookie_id":"<账号ID>","title":"练字字帖排版工具","description":"田字格排版学习工程","price":9.9,
       "images":["https://example.com/cover.jpg"],
       "delivery_bind":{"enabled":true,"content":"网盘链接 提取码"}}'`;

  return (
    <section className="section-panel">
      <SectionHeader
        title="OpenAPI 密钥"
        description="供外部 Agent / 脚本 / n8n 通过 /api/v1/open/* 创建商品、上下架与擦亮；密钥仅保存哈希。"
        icon={KeyRound}
        actions={(
          <a href="/docs" target="_blank" rel="noreferrer" className="ios-btn-secondary flex items-center gap-2 rounded-md px-3 py-2 text-sm">
            <ExternalLink className="h-4 w-4" />接口文档 /docs
          </a>
        )}
      />
      <div className="space-y-4 p-4">
        <div className="flex flex-wrap items-center gap-2">
          <input
            className="ios-input rounded-md px-3 py-2 text-sm"
            placeholder="密钥名称，如 n8n / claude-agent"
            value={name}
            onChange={e => setName(e.target.value)}
            maxLength={60}
          />
          <button type="button" onClick={handleCreate} disabled={creating} className="ios-btn-primary flex items-center gap-2 rounded-md px-3 py-2 text-sm">
            {creating ? <Loader2 className="h-4 w-4 animate-spin" /> : <Plus className="h-4 w-4" />}生成密钥
          </button>
        </div>

        {newKey && (
          <div className="rounded-md border border-amber-300 bg-amber-50 p-3 text-sm">
            <p className="font-semibold text-amber-800">请立即复制并妥善保存，关闭后无法再次查看完整密钥：</p>
            <div className="mt-2 flex items-center gap-2">
              <code className="min-w-0 flex-1 break-all rounded bg-white px-2 py-1 text-xs">{newKey}</code>
              <button type="button" onClick={() => copy(newKey)} className="ios-btn-secondary flex items-center gap-1 rounded-md px-2 py-1 text-xs"><Copy className="h-3.5 w-3.5" />复制</button>
              <button type="button" onClick={() => setNewKey('')} className="text-xs text-gray-500 hover:underline">我已保存</button>
            </div>
          </div>
        )}

        {loading ? (
          <p className="text-sm text-gray-500">加载中…</p>
        ) : keys.length === 0 ? (
          <p className="text-sm text-gray-500">暂无密钥</p>
        ) : (
          <div className="divide-y divide-gray-200 rounded-md border border-gray-200">
            {keys.map(k => (
              <div key={k.id} className="flex flex-wrap items-center justify-between gap-2 px-3 py-2 text-sm">
                <div className="min-w-0">
                  <span className="font-semibold text-gray-800">{k.name}</span>
                  <code className="ml-2 text-xs text-gray-500">{k.key_prefix}…</code>
                  {k.revoked && <span className="ml-2 rounded bg-gray-200 px-1.5 py-0.5 text-xs text-gray-600">已吊销</span>}
                  <p className="text-xs text-gray-400">创建 {k.created_at} · 最近使用 {k.last_used_at || '从未'}</p>
                </div>
                {!k.revoked && (
                  <button type="button" onClick={() => handleRevoke(k)} className="rounded-md p-2 text-red-500 hover:bg-red-50" aria-label="吊销">
                    <Trash2 className="h-4 w-4" />
                  </button>
                )}
              </div>
            ))}
          </div>
        )}

        <div>
          <div className="mb-1 flex items-center justify-between">
            <span className="text-xs font-semibold text-gray-600">curl 调用示例</span>
            <button type="button" onClick={() => copy(curlExample)} className="text-xs text-gray-500 hover:underline">复制</button>
          </div>
          <pre className="overflow-x-auto rounded-md bg-gray-900 p-3 text-xs text-gray-100">{curlExample}</pre>
        </div>
      </div>
    </section>
  );
};

export default OpenApiKeysPanel;
