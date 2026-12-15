// A text operation consumes the entire old document in Unicode scalars.
// +n retains, -n deletes, a string inserts. The committed operation wins
// insertion ties. Deletions consume only characters seen by their author.
const length = x => typeof x === 'string' ? [...x].length : Math.abs(x);

function push(out, x) {
  if (!x) return;
  const last = out.at(-1);
  if ((typeof last === 'string' && typeof x === 'string') ||
      (typeof last === 'number' && typeof x === 'number' && last * x > 0)) {
    out[out.length - 1] += x;
  } else out.push(x);
}

export function difference(before, after, caret, range) {
  // A replacement owns the entire selection, including a prefix/suffix the
  // new text happens to share with the old. Otherwise a concurrent deletion
  // can remove part of what the user actually typed.
  if (range && range[0] < range[1]) {
    const head = before.slice(0, range[0]), tail = before.slice(range[1]);
    if (after.length >= head.length + tail.length && after.startsWith(head) && after.endsWith(tail)) {
      return [[...head].length, -[...before.slice(...range)].length,
        after.slice(head.length, after.length - tail.length), [...tail].length].filter(Boolean);
    }
  }
  const a = [...before], b = [...after];
  let i = 0, j = 0;
  // The caret disambiguates an insertion/deletion inside repeated text.
  const prefix = caret == null ? a.length : Math.max(0, caret - Math.max(0, b.length - a.length));
  while (i < prefix && i < a.length && a[i] === b[i]) i++;
  while (j < Math.min(a.length, b.length) - i && a.at(-1-j) === b.at(-1-j)) j++;
  return [i, -(a.length-i-j), b.slice(i, b.length-j).join(''), j].filter(Boolean);
}

export function apply(text, op) {
  const chars = [...text], out = [];
  let pos = 0;
  for (const x of op) {
    if (typeof x === 'string') out.push(x);
    else {
      if (x > 0) out.push(chars.slice(pos, pos+x).join(''));
      pos += Math.abs(x);
    }
  }
  if (pos !== chars.length) throw Error('Incompatible document');
  return out.join('');
}

export function position(pos, op) {
  let next = 0;
  for (const x of op) {
    if (typeof x === 'string') next += length(x);
    else {
      if (x > 0) next += Math.min(pos, x);
      pos -= Math.abs(x);
      if (pos < 0) break;
    }
  }
  return next;
}

// Run two operation streams together. In sequence mode B consumes A's
// output, otherwise both consume the same input and get rebased in tandem.
function walk(left, right, sequence) {
  const a = [...left], b = [...right], u = [], v = [];
  while (a.length || b.length) {
    const x = a[0], y = b[0];
    if (sequence ? typeof x === 'number' && x < 0 : typeof x === 'string') {
      push(u, a.shift());
      if (!sequence) push(v, length(x));
    } else if (typeof y === 'string') {
      if (sequence) push(u, b.shift());
      else { push(v, b.shift()); push(u, length(y)); }
    } else {
      if (!a.length || !b.length) throw Error('Mismatched operations');
      const n = Math.min(length(x), length(y));
      if (sequence) {
        if (typeof x === 'string') {
          if (y > 0) push(u, [...x].slice(0,n).join(''));
        } else push(u, Math.sign(y)*n);
      } else {
        if (y > 0) push(u, Math.sign(x)*n);
        if (x > 0) push(v, Math.sign(y)*n);
      }
      for (const stream of [a,b]) {
        const value = stream[0];
        if (length(value) === n) stream.shift();
        else stream[0] = typeof value === 'string' ? [...value].slice(n).join('') :
          value - Math.sign(value)*n;
      }
    }
  }
  return [u,v];
}

function inverse(text, op) {
  let offset = 0;
  const chars = [...text];
  return op.map(part => {
    if (typeof part === 'string') return -length(part);
    const start = offset;
    offset += Math.abs(part);
    return part > 0 ? part : chars.slice(start, offset).join('');
  });
}

// An undo stack is a sequence of future local operations, newest first.
// Rebase each in turn so undo never removes another editor's insertion.
function rebaseStack(stack, remote) {
  for (let i = stack.length - 1; i >= 0; i--) {
    [remote, stack[i]] = walk(remote, stack[i], false);
  }
}

export class Replica {
  #undo = [];
  #redo = [];

  constructor(text) {
    this.text = text;
    this.pending = null;
    this.buffer = null;
  }

  input(value, caret, range) {
    if (value === this.text) return;
    const step = difference(this.text, value, caret, range);
    this.#redo = [];
    this.#record(step, this.#undo, value);
  }

  #record(step, stack, value) {
    stack.push(inverse(this.text, step));
    if (stack.length > 100) stack.shift();
    this.buffer = this.buffer ? walk(this.buffer, step, true)[0] : step;
    this.text = value;
  }

  history(redo) {
    const from = redo ? this.#redo : this.#undo;
    while (from.length) {
      const step = from.pop();
      const value = apply(this.text, step);
      if (value === this.text) continue;
      this.#record(step, redo ? this.#undo : this.#redo, value);
      let end = [...value].length;
      if (typeof step.at(-1) === 'number' && step.at(-1) > 0) end -= step.at(-1);
      return [...value].slice(0, end).join('').length;
    }
    return null;
  }

  send() {
    if (!this.pending && this.buffer) {
      this.pending = {id: crypto.randomUUID(), op: this.buffer};
      this.buffer = null;
    }
    return this.pending;
  }

  receive(changes, selection) {
    for (const change of changes) {
      if (this.pending && change.id === this.pending.id) {
        if (JSON.stringify(change.op) !== JSON.stringify(this.pending.op)) throw Error('Unexpected acknowledgement');
        this.pending = null;
        continue;
      }
      let remote = change.op;
      if (this.pending) [remote, this.pending.op] = walk(remote, this.pending.op, false);
      if (this.buffer) [remote, this.buffer] = walk(remote, this.buffer, false);
      rebaseStack(this.#undo, remote);
      rebaseStack(this.#redo, remote);
      this.text = apply(this.text, remote);
      selection = selection.map(p => position(p, remote));
    }
    return selection;
  }
}
