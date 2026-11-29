//! The `entelia-engine` distribution: the engine (which names no provider) with the providers
//! this build links. Another distribution links other providers without changing the engine.

#[allow(unused_mut)]
fn main() {
    let mut providers = entelia_engine::Providers::new();
    #[cfg(feature = "store-sqlite")]
    {
        providers = providers.store("sqlite", entelia_store_sqlite::factory);
    }
    #[cfg(feature = "store-postgres")]
    {
        providers = providers.store("postgres", entelia_store_postgres::factory);
    }
    #[cfg(feature = "workspace-fs")]
    {
        // `local` is the name 0.0.2 configurations use; removed at 0.1.0
        providers = providers
            .workspace("fs", entelia_workspace_fs::factory)
            .workspace("local", entelia_workspace_fs::factory);
    }
    #[cfg(feature = "effect-mcp")]
    {
        providers = providers.effect("mcp", entelia_effect_mcp::factory);
    }
    #[cfg(feature = "workspace-s3")]
    {
        providers = providers.workspace("s3", entelia_workspace_s3::factory);
    }
    // standalone: one binary, no services; a configuration's store and workspace sections
    // choose others (postgres, s3) as a chart chooses external services over bundled ones
    #[cfg(all(feature = "store-sqlite", feature = "workspace-fs"))]
    {
        providers = providers
            .default_section("store", serde_json::json!({"provider": "sqlite", "path": "engine.db"}))
            .default_section("workspace", serde_json::json!({"provider": "fs", "root": "workspaces"}));
    }
    entelia_engine::main_with(providers);
}
