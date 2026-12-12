"""Operator-only credit adjustments. No payment provider calls."""
from uuid import UUID

import click
from sqlalchemy import select

from credit_execution import try_acquire_analysis_lock
from credit_ledger import CreditError, _append, balance
from models import (
    CreditAnalysis, CreditLedgerEntry, CreditPurchase, CreditReportArtifact,
    CreditSupportResolution, CreditWallet, db,
)

UNCERTAIN = ("execution_unknown", "settlement_unknown")


def resolve_analysis(*, analysis_id, user_id, action, operator, reason):
    analysis_id = str(UUID(analysis_id))
    operator, reason = operator.strip(), reason.strip()
    if action not in {"release", "reimburse"} or not (1 <= len(operator) <= 100 and 1 <= len(reason) <= 500):
        raise CreditError("Indica una decisión válida, el operador y el motivo documentado.")
    lock = try_acquire_analysis_lock(user_id=user_id, analysis_id=analysis_id)
    if lock is None:
        raise CreditError("El análisis está en ejecución.")
    try:
        analysis = db.session.execute(select(CreditAnalysis).filter_by(
            id=analysis_id, user_id=user_id
        ).with_for_update()).scalar_one_or_none()
        if analysis is None:
            raise CreditError("Análisis no encontrado para ese usuario.")
        previous = db.session.get(CreditSupportResolution, analysis_id)
        if previous is not None:
            if previous.action != action:
                raise CreditError("El caso ya tiene una resolución diferente.")
            return previous.credits, False

        wallet = db.session.execute(select(CreditWallet).filter_by(
            user_id=user_id
        ).with_for_update()).scalar_one_or_none()
        if wallet is None:
            raise CreditError("Monedero no encontrado.")
        charge = CreditLedgerEntry.query.filter_by(
            user_id=user_id, entry_type="settle", reference_id=analysis_id
        ).one_or_none()
        artifact = db.session.get(CreditReportArtifact, analysis_id)
        uncertain = analysis.status in UNCERTAIN
        if action == "release":
            if analysis.status not in ("reserved", *UNCERTAIN) or charge or analysis.charged_credits:
                raise CreditError("La reserva no se puede liberar como análisis sin cargo.")
            credits = analysis.reserved_credits
            if artifact is not None:
                raise CreditError("Hay un informe conservado. Revisa la evidencia antes de liberar la reserva.")
            if wallet.reserved_credits < credits:
                raise CreditError("El saldo reservado no coincide con el análisis.")
            reserved_delta = -credits
        else:
            credits = analysis.charged_credits
            if (analysis.status != "consumed" or not credits or charge is None
                    or -(charge.available_delta + charge.reserved_delta) != credits):
                raise CreditError("No hay un cargo confirmado que coincida con el análisis.")
            if artifact is not None:
                raise CreditError("Hay un informe conservado. Comprueba su entrega antes de ajustar el saldo.")
            reserved_delta = 0

        wallet.available_credits += credits
        wallet.reserved_credits += reserved_delta
        analysis.status = "released"
        if credits and not _append(user_id, "support_" + action, credits, reserved_delta,
                                   "support:" + analysis_id, analysis_id):
            raise CreditError("Ya existe un movimiento de soporte para este análisis.")
        db.session.add(CreditSupportResolution(analysis_id=analysis_id, action=action,
                                               operator=operator, reason=reason, credits=credits))
        db.session.flush()
        if uncertain:
            pending = CreditAnalysis.query.filter(CreditAnalysis.user_id == user_id,
                                                  CreditAnalysis.status.in_(UNCERTAIN)).first()
            review = CreditPurchase.query.filter_by(user_id=user_id, status="refund_review").first()
            if pending is None and review is None:
                wallet.frozen = False
        db.session.commit()
        return credits, True
    except Exception:
        db.session.rollback()
        raise
    finally:
        lock.release()


def register_credit_support_cli(app):
    @app.cli.command("inspect-credit-analysis")
    @click.option("--analysis-id", required=True, type=click.UUID)
    @click.option("--user-id", required=True, type=click.IntRange(min=1))
    def inspect_command(analysis_id, user_id):
        """Show the recorded charge, report and support resolution for one analysis."""
        analysis_id = str(analysis_id)
        analysis = CreditAnalysis.query.filter_by(id=analysis_id, user_id=user_id).one_or_none()
        if analysis is None:
            raise click.ClickException("Análisis no encontrado para ese usuario.")
        charge = CreditLedgerEntry.query.filter_by(
            user_id=user_id, entry_type="settle", reference_id=analysis_id
        ).one_or_none()
        resolution = db.session.get(CreditSupportResolution, analysis_id)
        artifact = db.session.get(CreditReportArtifact, analysis_id)
        click.echo(
            f"estado={analysis.status}, reserva_original={analysis.reserved_credits}, "
            f"cargo_registrado={analysis.charged_credits}, "
            f"cargo_en_libro={-(charge.available_delta + charge.reserved_delta) if charge else 0}, "
            f"informe_conservado={artifact is not None}, "
            f"resolución={resolution.action if resolution else 'pendiente'}"
        )

    @app.cli.command("resolve-credit-analysis")
    @click.option("--analysis-id", required=True, type=click.UUID)
    @click.option("--user-id", required=True, type=click.IntRange(min=1))
    @click.option("--action", required=True, type=click.Choice(["release", "reimburse"]))
    @click.option("--operator", required=True)
    @click.option("--reason", required=True)
    def resolve_command(analysis_id, user_id, action, operator, reason):
        """Resolve an investigated FIFO analysis and journal its credit adjustment."""
        try:
            credits, applied = resolve_analysis(analysis_id=str(analysis_id), user_id=user_id,
                                                action=action, operator=operator, reason=reason)
        except CreditError as exc:
            raise click.ClickException(str(exc)) from exc
        wallet = balance(user_id)
        click.echo(f"{'aplicado' if applied else 'ya resuelto'}: {credits} créditos, "
                   f"disponibles={wallet['available']}, reservados={wallet['reserved']}, "
                   f"bloqueado={wallet['frozen']}")
