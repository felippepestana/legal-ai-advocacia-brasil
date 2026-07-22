export function classifyApiError(error) {
  if (error?.status === 401 || error?.status === 403) {
    return {
      status: 'invalid',
      message: 'Chave de acesso inválida ou sem permissão para este escritório.',
    }
  }

  return {
    status: 'unavailable',
    message: 'Não foi possível acessar a API. Tente novamente em alguns instantes.',
  }
}
