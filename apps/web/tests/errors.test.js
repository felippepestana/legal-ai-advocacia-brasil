import test from 'node:test'
import assert from 'node:assert/strict'
import { classifyApiError } from '../src/api/errors.js'

test('classifies authentication failures without reporting the API as offline', () => {
  assert.deepEqual(classifyApiError({ status: 401 }), {
    status: 'invalid',
    message: 'Chave de acesso inválida ou sem permissão para este escritório.',
  })
  assert.equal(classifyApiError({ status: 403 }).status, 'invalid')
})

test('classifies network and server failures as unavailable', () => {
  assert.equal(classifyApiError(new TypeError('fetch failed')).status, 'unavailable')
  assert.equal(classifyApiError({ status: 500 }).status, 'unavailable')
})
