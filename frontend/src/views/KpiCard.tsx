import type { ReactNode } from 'react';
import { Card, CardContent } from '../components/ui/card';

export interface KpiCardProps {
  label: string;
  value: ReactNode;
  hint?: string;
  icon?: ReactNode;
}

export function KpiCard({ label, value, hint, icon }: KpiCardProps) {
  return (
    <Card className="min-w-0 transition-colors hover:border-border-strong">
      <CardContent className="flex flex-col gap-1.5 p-4">
        <div className="flex items-center justify-between gap-2 text-[11px] font-medium text-muted">
          <span className="whitespace-nowrap truncate">{label}</span>
          {icon && (
            <span className="inline-flex h-6 w-6 shrink-0 items-center justify-center rounded-md bg-accent/10 text-accent">
              {icon}
            </span>
          )}
        </div>
        <div className="truncate text-xl font-semibold tracking-tight text-foreground">{value}</div>
        {hint && <div className="truncate text-[11px] text-muted">{hint}</div>}
      </CardContent>
    </Card>
  );
}
