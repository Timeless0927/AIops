"""Gateway runtime adapter for time-based Incident lifecycle transitions."""

from __future__ import annotations

import logging
import os
import sqlite3
import threading

from apps.service_http import record_sqlite_error

from .connector_identity import ConnectorIdentity
from .gateway_db import GatewayDatabase
from .incident import IncidentService
from .connector_commands import ConnectorCommands
from .resource_catalog import ResourceCatalog
from .investigation_routing import persist_alert_request_in


def incident_service(database: GatewayDatabase, *, alert_sources=None) -> IncidentService:
    return IncidentService(
        database,
        ResourceCatalog(database),
        ConnectorIdentity(database),
        stabilization_seconds=float(os.getenv("AIOPS_INCIDENT_STABILIZATION_SECONDS", "300")),
        reopen_seconds=float(os.getenv("AIOPS_INCIDENT_REOPEN_SECONDS", "86400")),
        diagnosis_request_ttl_seconds=float(os.getenv("AIOPS_DIAGNOSIS_REQUEST_TTL_SECONDS", "900")),
        persist_alert_request_in=persist_alert_request_in,
        alert_sources=alert_sources,
    )


def user_incident_resolution(database, *, authorities, executions, governed_actions, audit, clock, id_factory):
    from .change_plan_phases import ChangePlanPhases
    from .connector_enrollments import ConnectorEnrollments
    from .identity_administration import IdentityAdministration
    from .resource_authorization import ResourceAuthorization
    from .user_incident_resolution import UserIncidentResolution

    authorization = ResourceAuthorization(database, ResourceCatalog(database), ConnectorEnrollments(database), clock=clock)
    return UserIncidentResolution(database, clock=clock, id_factory=id_factory,
        user_active_in=IdentityAdministration.user_active_in,
        authorize_resource_read_in=authorization.authorize_resource_read_in,
        authorities=authorities, executions=executions, governed_actions=governed_actions,
        phases=ChangePlanPhases(), audit=audit)


def start_incident_reconciler(
    incidents: IncidentService,
    *,
    connector_commands: ConnectorCommands | None = None,
    interval_seconds: float = 1.0,
    stop_event: threading.Event | None = None,
) -> threading.Thread:
    stop = stop_event or threading.Event()

    def reconcile() -> None:
        while not stop.is_set():
            try:
                if connector_commands is not None:
                    connector_commands.reconcile_unknown_outcomes()
                incidents.reconcile_due()
            except Exception as exc:
                if isinstance(exc, sqlite3.Error):
                    record_sqlite_error("aiops-k8s-gateway")
                logging.exception("Incident lifecycle reconciliation failed")
            stop.wait(interval_seconds)

    thread = threading.Thread(target=reconcile, name="incident-reconciler", daemon=True)
    thread.start()
    return thread
