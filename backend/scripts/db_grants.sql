-- Runtime privileges for the three database roles; psql variables: app, identity, system.
-- Roles are created outside migrations (NOLOGIN, NOSUPERUSER, NOBYPASSRLS in disposable gates).
GRANT USAGE ON SCHEMA public TO :"app", :"identity", :"system";

GRANT SELECT, INSERT, UPDATE ON t_tenant, t_project TO :"app";
GRANT SELECT, INSERT, UPDATE, DELETE ON
    t_instance, t_instance_spec, t_instance_status,
    t_operation, t_operation_fence, t_idempotency_request, t_audit_event,
    t_user_account, t_project_membership, t_user_session, t_instance_placement
TO :"app";
GRANT SELECT ON t_region, t_site, t_node TO :"app";
GRANT SELECT, INSERT, UPDATE ON t_node_allocation, t_image_use TO :"app";
GRANT SELECT, INSERT, UPDATE, DELETE ON t_image, t_system_setting, t_image_replica TO :"app";
GRANT UPDATE (image_pool) ON t_node TO :"app";

GRANT SELECT, UPDATE ON t_node TO :"identity";
GRANT SELECT, INSERT, UPDATE ON t_node_enrollment, t_node_certificate TO :"identity";
GRANT SELECT, INSERT ON t_system_audit_event, t_node_identity_event TO :"identity";

GRANT kvm_system TO :"system";
GRANT SELECT ON t_instance, t_instance_spec, t_instance_placement, t_instance_status, t_operation,
    t_node, t_node_certificate TO kvm_system;
GRANT SELECT, UPDATE ON t_image TO kvm_system;
GRANT SELECT, INSERT, UPDATE, DELETE ON t_image_replica TO kvm_system;
GRANT SELECT ON t_system_setting TO kvm_system;
GRANT UPDATE (observed_generation, observed_state, conditions) ON t_instance_status TO kvm_system;
