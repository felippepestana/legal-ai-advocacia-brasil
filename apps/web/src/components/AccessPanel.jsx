import { KeyRound, Loader2, LogOut, ShieldCheck } from 'lucide-react'
import { Button, Card, CardContent, CardDescription, CardHeader, CardTitle } from './ui'

export default function AccessPanel({
  status,
  message,
  keyInput,
  onKeyInputChange,
  onSubmit,
  onLogout,
}) {
  if (status === 'valid') {
    return (
      <div className="mb-6 flex flex-wrap items-center justify-between gap-3 rounded-xl border border-emerald-200 bg-emerald-50 px-4 py-3">
        <div className="flex items-center gap-2 text-sm font-medium text-emerald-800">
          <ShieldCheck className="h-5 w-5" />
          Acesso autenticado ao escritório
        </div>
        <Button variant="outline" onClick={onLogout}>
          <LogOut className="mr-2 inline h-4 w-4" />
          Sair
        </Button>
      </div>
    )
  }

  return (
    <Card className="mb-6 border-indigo-200">
      <CardHeader>
        <CardTitle icon={KeyRound}>Acessar escritório</CardTitle>
        <CardDescription>
          Informe a chave fornecida pelo administrador. Ela fica armazenada apenas neste navegador.
        </CardDescription>
      </CardHeader>
      <CardContent>
        <form className="flex flex-col gap-3 sm:flex-row sm:items-end" onSubmit={onSubmit}>
          <label className="flex-1 text-sm" htmlFor="office-api-key">
            <span className="mb-1 block font-medium text-slate-700">Chave de acesso</span>
            <input
              id="office-api-key"
              type="password"
              autoComplete="current-password"
              value={keyInput}
              onChange={(event) => onKeyInputChange(event.target.value)}
              placeholder="Digite sua chave de acesso"
              required
              className="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-indigo-500 focus:outline-none focus:ring-2 focus:ring-indigo-200"
            />
          </label>
          <button
            type="submit"
            disabled={status === 'checking' || !keyInput.trim()}
            className="rounded-lg bg-indigo-600 px-4 py-2 text-sm font-medium text-white transition hover:bg-indigo-700 disabled:opacity-50"
          >
            {status === 'checking' && <Loader2 className="mr-2 inline h-4 w-4 animate-spin" />}
            {status === 'checking' ? 'Validando...' : 'Entrar'}
          </button>
        </form>
        {message && (
          <p
            className={`mt-3 rounded-lg px-3 py-2 text-sm ${
              status === 'invalid'
                ? 'bg-red-50 text-red-700'
                : 'bg-amber-50 text-amber-800'
            }`}
            role="alert"
            aria-live="polite"
          >
            {message}
          </p>
        )}
      </CardContent>
    </Card>
  )
}
