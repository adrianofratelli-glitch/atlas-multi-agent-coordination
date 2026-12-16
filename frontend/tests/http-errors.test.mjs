import test from 'node:test';
import assert from 'node:assert/strict';
import { detailText } from '../src/httpErrors.js';

test('string detail passes through', () => {
  assert.equal(detailText('limite do A/B excedido (3 por minuto)'), 'limite do A/B excedido (3 por minuto)');
});

test('422 list joins msg, never an object', () => {
  assert.equal(detailText([{ msg: 'String should have at least 3 characters', loc: ['body', 'message'] }, { msg: 'Field required' }]),
    'String should have at least 3 characters; Field required');
});

test('odd shapes give null so the caller uses the status line', () => {
  for (const d of [undefined, null, 42, {}, [], [{}], [{ msg: { a: 1 } }]]) assert.equal(detailText(d), null);
});
