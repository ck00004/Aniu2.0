import assert from 'node:assert/strict'
import test from 'node:test'
import { phaseName, failureText, stepName, versionName } from '../src/features/database/status.ts'

test('migration shows actionable localized phases and failures',()=>{
  assert.match(phaseName('backup'),/一致性备份/)
  assert.match(phaseName('restore'),/交易意图/)
  assert.match(failureText('space'),/空间/)
  assert.match(failureText('unsupported_version'),/版本/)
  assert.match(failureText('foreign_key'),/外键/)
  assert.equal(failureText('/secret/path'),failureText(undefined))
})
test('fresh installs, upgrades and repairs have distinct labels',()=>{
  assert.equal(versionName('empty'),'新建数据库')
  assert.equal(versionName('2.0.0'),'2.0.0')
  assert.equal(stepName('repair'),'结构修复')
  assert.equal(stepName('upgrade'),'版本升级')
})
