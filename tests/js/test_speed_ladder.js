'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');

const { _PhilipsAirPurifierAccessory: Accessory } = require(path.join(__dirname, '..', '..', 'index.js'));

function withLadder(speedModes) {
  const acc = Object.create(Accessory.prototype);
  acc.state = { speedModes };
  return acc;
}

test('speed ladder splits the slider into equal bands and round-trips', () => {
  const ladder = ['sleep', 'speed1', 'speed2', 'speed3', 'speed4', 'speed5', 'turbo'];
  const acc = withLadder(ladder);
  for (const mode of ladder) {
    assert.equal(acc.modeForSpeed(acc.speedForMode(mode)), mode);
  }
  assert.equal(acc.modeForSpeed(1), 'sleep');
  assert.equal(acc.modeForSpeed(100), 'turbo');
  assert.equal(acc.speedForMode('turbo'), 100);
});

test('modes outside the ladder and models without one use the fixed tables', () => {
  assert.equal(withLadder(['sleep', 'speed1', 'turbo']).speedForMode('auto'), 100);
  const generic = withLadder(null);
  assert.equal(generic.speedForMode('medium'), 50);
  assert.equal(generic.modeForSpeed(20), 'sleep');
  assert.equal(generic.modeForSpeed(50), 'medium');
  assert.equal(generic.modeForSpeed(90), 'turbo');
  // Top speed reads back as 100%, so the slider doesn't jump after being set to 100.
  assert.equal(generic.speedForMode('turbo'), 100);
  for (const mode of ['sleep', 'medium', 'turbo']) {
    assert.equal(generic.modeForSpeed(generic.speedForMode(mode)), mode);
  }
});
