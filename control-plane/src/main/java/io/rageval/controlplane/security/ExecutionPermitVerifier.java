package io.rageval.controlplane.security;

/**
 * Consult the current grant, frozen scope, lease and expiry for each attempt.
 * #9 and #15 can supply a database-backed implementation. Never allocate a
 * query attempt or consume a sealed-study slot during this check.
 */
@FunctionalInterface
public interface ExecutionPermitVerifier {
    void verify(ExecutionPermit permit);
}
