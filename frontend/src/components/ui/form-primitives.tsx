import * as React from 'react';
import { cn } from '../../lib/utils';

export const FORM_CONTROL_CLASS =
  'h-8 w-full rounded-lg border border-border-subtle bg-surface px-2.5 text-xs text-foreground ' +
  'shadow-[0_1px_2px_rgba(15,23,42,0.03)] transition-colors hover:border-border-strong ' +
  'focus:border-accent focus:outline-none focus:ring-2 focus:ring-accent/20 ' +
  'disabled:cursor-not-allowed disabled:bg-surface-muted/40 disabled:opacity-55';

export const FORM_TEXTAREA_CLASS =
  'w-full resize-y rounded-lg border border-border-subtle bg-surface px-3 py-2 text-xs leading-5 text-foreground ' +
  'shadow-[0_1px_2px_rgba(15,23,42,0.03)] transition-colors hover:border-border-strong ' +
  'focus:border-accent focus:outline-none focus:ring-2 focus:ring-accent/20 ' +
  'disabled:cursor-not-allowed disabled:bg-surface-muted/40 disabled:opacity-55';

export interface SwitchControlProps {
  checked: boolean;
  onChange: (checked: boolean) => void;
  disabled?: boolean;
  testId?: string;
  ariaLabel?: string;
  title?: string;
  size?: 'sm' | 'md';
}

export function SwitchControl({
  checked,
  onChange,
  disabled,
  testId,
  ariaLabel,
  title,
  size = 'md',
}: SwitchControlProps) {
  const isSmall = size === 'sm';
  return (
    <span
      title={title}
      className={cn(
        'relative inline-flex shrink-0 items-center rounded-full transition-colors focus-within:ring-2 focus-within:ring-accent/35',
        isSmall ? 'h-4 w-7' : 'h-5 w-9',
        checked ? 'bg-accent' : 'bg-border-strong/80',
        disabled ? 'opacity-50' : 'cursor-pointer',
      )}
    >
      <input
        type="checkbox"
        data-testid={testId}
        aria-label={ariaLabel}
        checked={checked}
        disabled={disabled}
        onChange={(event) => onChange(event.target.checked)}
        className="peer absolute inset-0 z-10 m-0 h-full w-full cursor-pointer opacity-0 disabled:cursor-not-allowed"
      />
      <span
        aria-hidden="true"
        className={cn(
          'pointer-events-none inline-block rounded-full bg-white shadow-sm transition-transform',
          isSmall
            ? cn('h-3 w-3', checked ? 'translate-x-3.5' : 'translate-x-0.5')
            : cn('h-3.5 w-3.5', checked ? 'translate-x-[18px]' : 'translate-x-0.5'),
        )}
      />
    </span>
  );
}

export interface SettingSwitchRowProps {
  label: string;
  description?: string;
  protocolKey?: string;
  checked: boolean;
  onChange: (checked: boolean) => void;
  disabled?: boolean;
  testId?: string;
  badge?: React.ReactNode;
  compact?: boolean;
}

export function SettingSwitchRow({
  label,
  description,
  protocolKey,
  checked,
  onChange,
  disabled,
  testId,
  badge,
  compact = false,
}: SettingSwitchRowProps) {
  return (
    <label
      title={protocolKey}
      className={cn(
        'flex items-center justify-between gap-3 rounded-lg border border-border-subtle/85 bg-surface-muted/25 transition-colors',
        compact ? 'px-2.5 py-2' : 'px-3 py-2.5',
        !disabled && 'cursor-pointer hover:border-border-strong/80 hover:bg-surface-muted/45',
        disabled && 'opacity-75',
      )}
    >
      <span className="flex min-w-0 flex-1 flex-col gap-0.5">
        <span className="flex flex-wrap items-center gap-1.5">
          <span className="text-xs font-medium text-foreground">{label}</span>
          {badge}
        </span>
        {description && <span className="text-[11px] leading-4 text-muted">{description}</span>}
      </span>
      <SwitchControl checked={checked} onChange={onChange} disabled={disabled} testId={testId} />
    </label>
  );
}

export interface EmptyStateBoxProps {
  icon?: React.ComponentType<{ className?: string }>;
  title: string;
  hint?: string;
  className?: string;
  testId?: string;
}

export function EmptyStateBox({
  icon: Icon,
  title,
  hint,
  className,
  testId,
}: EmptyStateBoxProps) {
  return (
    <div
      data-testid={testId}
      className={cn(
        'flex flex-col items-center justify-center gap-1.5 rounded-lg border border-dashed border-border-subtle bg-surface-muted/20 px-4 py-6 text-center',
        className,
      )}
    >
      {Icon && (
        <span className="inline-flex h-8 w-8 items-center justify-center rounded-full border border-border-subtle/80 bg-surface text-muted">
          <Icon className="h-4 w-4" />
        </span>
      )}
      <span className="text-xs font-medium text-foreground/85">{title}</span>
      {hint && <span className="max-w-md text-[11px] leading-4 text-muted">{hint}</span>}
    </div>
  );
}
