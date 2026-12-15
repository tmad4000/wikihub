// Browser-independent editing scenarios. Use the same send/receive protocol
// as the live editor, with an ordered log and deliberately lost responses.
import assert from 'node:assert/strict';
import {Replica, apply} from '../../app/static/js/live-ot.mjs';

function room(text) {
  const clients = Array.from({length:3}, () => ({editor:new Replica(text), rev:0}));
  const log = [];
  function exchange(c, loseReply = false) {
    const op = c.editor.send();
    if (op && c.rev === log.length) {
      log.push(structuredClone(op));
      text = apply(text, op.op);
    }
    if (loseReply) return;
    c.editor.receive(log.slice(c.rev), [0,0]);
    c.rev = log.length;
  }
  function settle() {
    for (let pass = 0; pass < 10; pass++) {
      for (const c of clients) exchange(c);
      if (clients.every(c => !c.editor.pending && !c.editor.buffer && c.rev === log.length)) break;
    }
    for (const c of clients) {
      assert.equal(c.editor.text, text);
      assert.equal(c.rev, log.length);
      assert(!c.editor.pending && !c.editor.buffer);
    }
    return text;
  }
  return {clients, exchange, settle};
}

const scenario = room('# Notes');
const [a,b,c] = scenario.clients;
a.editor.input('# North', 7, [2,7]);
b.editor.input('# NoSouth', 9, [4,7]);
c.editor.input('# NEasts', 7, [3,6]);
scenario.exchange(b, true);
b.editor.input(b.editor.text + ' 🎶');
const merged = scenario.settle();
for (const word of ['North','South','East','🎶']) assert(merged.includes(word));
a.editor.history(false);
assert.equal(scenario.settle(), merged.replace('North','Notes'));
a.editor.history(true);
assert.equal(scenario.settle(), merged);

let seed = 123;
function draw(n) {
  seed = (1664525 * seed + 1013904223) >>> 0;
  return Math.floor(seed / 4294967296 * n);
}
for (let run = 0; run < 5000; run++) {
  const {clients, exchange, settle} = room('\n🙂hello world\n');
  for (let edit = 0; edit < 18; edit++) {
    const client = clients[draw(3)], chars = [...client.editor.text];
    chars.splice(draw(chars.length+1), draw(4), ['','🐈','hi','\n','🪐🎶'][draw(5)]);
    if (draw(4)) client.editor.input(chars.join(''));
    else client.editor.history(draw(2));
    if (draw(2)) exchange(client, draw(10) < 2);
  }
  settle();
}
console.log('Overlap, undo/redo and 5000 seeded three-client sessions passed');
