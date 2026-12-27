import { lazy, Suspense, useEffect, useState } from 'react';
import Layout from './components/Layout';
import { Loading } from './components/Ui';
import { Toaster } from '@/components/ui/sonner';
import { TooltipProvider } from '@/components/ui/tooltip';
import { AuthProvider, useAuth } from './context/AuthContext';
import LoginPage from './pages/LoginPage';
import type { PageKey } from './types';

const BacktestPage = lazy(() => import('./pages/BacktestPage'));
const BacktestPerfPage = lazy(() => import('./pages/BacktestPerfPage'));
const DataPage = lazy(() => import('./pages/DataPage'));
const OptimizePage = lazy(() => import('./pages/OptimizePage'));
const PaperPage = lazy(() => import('./pages/PaperPage'));
const ScreenerPage = lazy(() => import('./pages/ScreenerPage'));
const StrategyPage = lazy(() => import('./pages/StrategyPage'));

const validPages: PageKey[] = ['backtest', 'paper', 'data', 'strategy', 'screener', 'optimize'];

/** hash 路由解析：
 *  #/backtest = 列表；#/backtest/<reportId> = 该报告详情；
 *  #/backtest/<reportId>/perf = 该报告的耗时分析独立界面；
 *  #/backtest/batch/<jobId> = 多账户批次结果横评；#/backtest/batch/<jobId>/report/<reportId> = 批次内单报告。
 *  其余页面键不带子资源。 */
const parseHash = (): { page: PageKey; reportId?: string; batchJobId?: string; perf?: boolean } => {
  const segments = window.location.hash.replace(/^#\/?/, '').split('/').filter(Boolean);
  const key = (segments[0] ?? '') as PageKey;
  const page = validPages.includes(key) ? key : 'backtest';
  if (page !== 'backtest') return { page };
  // 批次子路由：#/backtest/batch/<jobId>[/report/<reportId>]
  if (segments[1] === 'batch') {
    const batchJobId = segments[2] ? decodeURIComponent(segments[2]) : undefined;
    const reportId = segments[3] === 'report' && segments[4]
      ? decodeURIComponent(segments[4]) : undefined;
    return { page, batchJobId, reportId };
  }
  // 单报告详情：#/backtest/<reportId>；第三段 === 'perf' → 耗时分析独立页。
  const reportId = segments[1] ? decodeURIComponent(segments[1]) : undefined;
  const perf = segments[2] === 'perf' && !!reportId;
  return { page, reportId, perf };
};

export default function App() {
  return (
    <AuthProvider>
      <AuthGate />
    </AuthProvider>
  );
}

/** 登录门禁：initializing 显示 Loading；未登录只渲染登录页；已登录才渲染工作台。
 *  路由解析（含 t2 的 backtest reportId 子资源 / batch 批次子路由）保持不变。 */
function AuthGate() {
  const { user, initializing } = useAuth();
  const [{ page, reportId, batchJobId, perf }, setRoute] = useState(parseHash);

  useEffect(() => {
    const onHashChange = () => setRoute(parseHash());
    window.addEventListener('hashchange', onHashChange);
    return () => window.removeEventListener('hashchange', onHashChange);
  }, []);

  const navigate = (next: PageKey) => {
    window.location.hash = `/${next}`;
    setRoute({ page: next });
    window.scrollTo({ top: 0, behavior: 'smooth' });
  };

  if (initializing) {
    return (
      <div className="grid min-h-screen place-items-center bg-background">
        <Loading label="正在校验登录状态" />
      </div>
    );
  }

  if (!user) {
    return (
      <TooltipProvider>
        <LoginPage />
        <Toaster position="top-right" richColors closeButton />
      </TooltipProvider>
    );
  }

  return (
    <TooltipProvider>
      <Layout page={page} onNavigate={navigate}>
        <Suspense fallback={<Loading label="正在载入工作空间" />}>
          {page === 'screener' && <ScreenerPage />}
          {page === 'backtest' && perf && reportId
            ? <BacktestPerfPage reportId={reportId} />
            : null}
          {page === 'backtest' && !(perf && reportId) && (
            <BacktestPage initialReportId={reportId} initialBatchJobId={batchJobId} />
          )}
          {page === 'paper' && <PaperPage />}
          {page === 'data' && <DataPage />}
          {page === 'strategy' && <StrategyPage />}
          {page === 'optimize' && <OptimizePage />}
        </Suspense>
      </Layout>
      <Toaster position="top-right" richColors closeButton />
    </TooltipProvider>
  );
}
