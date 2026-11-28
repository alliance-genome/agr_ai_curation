// Verify the configured Vitest sequencer partitions the actual CI suite exactly once.
import assert from 'node:assert/strict'
import { createVitest, parseCLI } from 'vitest/node'

async function testFiles(...args) {
  const { options } = parseCLI(['vitest', 'run', ...args])
  const ctx = await createVitest('test', options)
  try {
    const files = await ctx.globTestSpecifications()
    // "vitest list --filesOnly" returns discovery results before sharding.
    const sequencer = new ctx.config.sequence.sequencer(ctx)
    const selected = ctx.config.shard ? await sequencer.shard(files) : files
    return selected.map(file => file.moduleId)
  } finally {
    await ctx.close()
  }
}

const count = Number(process.argv[2])
assert(Number.isSafeInteger(count) && count > 0, 'Expected a positive matrix shard count')
const baseline = await testFiles()
const combined = []
for (let index = 1; index <= count; index++) {
  const files = await testFiles(`--shard=${index}/${count}`)
  assert(files.length > 0, `Shard ${index} selected no files`)
  combined.push(...files)
}
assert.deepEqual(combined.sort(), baseline.sort())
console.log(`All ${baseline.length} Vitest files accounted for across ${count} shards`)
