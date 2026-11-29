import { Suspense } from 'react';
import { LiveSidebar } from '@/components/console/live-sidebar';

export const dynamic = 'force-dynamic';

export default function LiveLayout({ children }: { children: React.ReactNode }) {
  return (
    <div className='min-h-screen bg-[radial-gradient(circle_at_top_left,rgba(99,102,241,0.16),transparent_22%),radial-gradient(circle_at_top_right,rgba(56,189,248,0.12),transparent_24%),linear-gradient(180deg,#eef4ff_0%,#f7f9fc_42%,#f4f7fb_100%)] text-slate-900'>
      <div className='mx-auto grid min-h-screen max-w-[1760px] lg:grid-cols-[280px_minmax(0,1fr)]'>
        <Suspense fallback={null}><LiveSidebar /></Suspense>
        <main className='relative overflow-hidden px-4 py-4 sm:px-6 lg:px-8 lg:py-6'>
          <div className='pointer-events-none absolute left-12 top-0 h-52 w-52 rounded-full bg-indigo-200/30 blur-3xl' />
          <div className='pointer-events-none absolute right-0 top-24 h-64 w-64 rounded-full bg-sky-200/30 blur-3xl' />
          <div className='relative flex flex-col gap-5'>
            {children}
          </div>
        </main>
      </div>
    </div>
  );
}
