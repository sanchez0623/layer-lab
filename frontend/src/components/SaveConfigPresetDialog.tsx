import { useEffect, useState } from 'react';
import { Loader2, Save } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from '@/components/ui/dialog';
import { Input } from '@/components/ui/input';

/**
 * 回测配置命名弹窗（新建 / 另存为新配置 / 改名共用）。
 *
 * 名称校验：非空 + 长度由前端即时提示；重名 / 超上限由后端 409 兜底，
 * 错误文本（error）由父级从 ApiError.message 透传，显示在弹窗内红字，不关闭弹窗。
 */
export default function SaveConfigPresetDialog({
  open, onOpenChange, title, description, initialName = '',
  submitLabel = '保存', busy = false, error = '', onSubmit,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  title: string;
  description?: string;
  initialName?: string;
  submitLabel?: string;
  busy?: boolean;
  /** 后端返回的错误（如「已存在同名配置」409），在弹窗内红字展示。 */
  error?: string;
  onSubmit: (name: string) => void;
}) {
  const [name, setName] = useState(initialName);
  const [localError, setLocalError] = useState('');

  // 每次打开都用最新的初始名称（另存为 / 改名各自语义不同）。
  useEffect(() => {
    if (open) {
      setName(initialName);
      setLocalError('');
    }
  }, [open, initialName]);

  const submit = () => {
    const trimmed = name.trim();
    if (!trimmed) { setLocalError('配置名称不能为空。'); return; }
    if (trimmed.length > 60) { setLocalError('配置名称最多 60 个字符。'); return; }
    setLocalError('');
    onSubmit(trimmed);
  };

  return (
    <Dialog open={open} onOpenChange={(next) => { if (!busy) onOpenChange(next); }}>
      <DialogContent className="max-w-md">
        <DialogHeader>
          <DialogTitle>{title}</DialogTitle>
          {description && <DialogDescription>{description}</DialogDescription>}
        </DialogHeader>
        <div className="flex flex-col gap-1">
          <span className="text-[13px] font-medium text-foreground/80">配置名称</span>
          <Input
            value={name}
            autoFocus
            maxLength={60}
            placeholder="如：手工300001-默认参数"
            aria-label="配置名称"
            onChange={(event) => { setName(event.target.value); setLocalError(''); }}
            onKeyDown={(event) => {
              if (event.key === 'Enter') { event.preventDefault(); submit(); }
            }}
          />
          {localError && <small className="text-[10px] leading-4 text-destructive">{localError}</small>}
          {error && <small className="text-[10px] leading-4 text-destructive">{error}</small>}
        </div>
        <div className="flex justify-end gap-2">
          <Button variant="ghost" type="button" onClick={() => onOpenChange(false)} disabled={busy}>取消</Button>
          <Button type="button" onClick={submit} disabled={busy}>
            {busy ? <Loader2 className="animate-spin" /> : <Save />}{busy ? '保存中' : submitLabel}
          </Button>
        </div>
      </DialogContent>
    </Dialog>
  );
}
