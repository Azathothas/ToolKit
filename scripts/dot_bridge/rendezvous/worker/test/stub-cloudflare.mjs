// Stand-in for the runtime module `cloudflare:workers` in the unit tests: the base class stores ctx and env, as the
// real one does.
export class DurableObject {
  constructor(ctx, env) {
    this.ctx = ctx;
    this.env = env;
  }
}
