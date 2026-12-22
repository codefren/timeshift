import datetime
import logging
from typing import List, Sequence, Optional, Union

import pandas as pd
from PIL import Image
from fastapi import APIRouter, Depends, Query, HTTPException
from pydantic import BaseModel
from pydantic.types import PastDate
from sqlmodel import desc, asc, Session, select, and_, or_, func, case
from dependencies import SessionDep, get_current_user, PaginationDep, UsersFiltersDep, require_permission
from SQLModels import (
    Users,
    UserDetail,
    UserAddress,
    UserDepartments,
    UserPicture, UsersList, UserWeekHoursBalance, UserTotalHoursBalance,
    WorkLogs, Roles
)
from .models import UserResponse, UserCreation, UserCompleteResponse, UserUpdate, AppDataResponse, UsersWorkingSimple, \
    UserWorkedHoursResponse, UsersWorkedHoursArgs, UserDepartmentAssignment

from .objects import WorkedHoursPeriods, UsersWorkedHoursDetailedArgs, UserWorkedHoursDetailedResponse, apply_vacations

router = APIRouter(
    prefix="/api/employees",
    tags=["Employees"],
    dependencies=[Depends(get_current_user)],
    responses={404: {"description": "Not found"}},
)


def _is_full_admin(permissions) -> bool:
    return "view:All" in permissions


def _get_managed_user(db: Session, current_user: Users, user_id: int) -> Users:
    """Devuelve el usuario si current_user puede gestionarlo; 404/403 en caso contrario."""
    model = Users.get(db, user_id)
    if not model:
        raise HTTPException(status_code=404, detail="User not found")
    if user_id not in current_user.get_manageable_users_ids(db):
        raise HTTPException(status_code=403, detail="No tienes permiso para gestionar a este usuario")
    return model


def _check_role_assignment(db: Session, current_user: Users, role_name: Optional[str]) -> None:
    """Solo un administrador puede conceder un rol de administrador."""
    role = Roles.get_by_name(db, role_name) if role_name else None
    if role and _is_full_admin({p.permission.PermissionName for p in role.permissions}) \
            and not _is_full_admin(current_user.permissions):
        raise HTTPException(status_code=403, detail="No tienes permiso para asignar este rol")


def _restrict_user_ids(db: Session, current_user: Users,
                       user_id: Optional[Union[int, List[int]]]) -> Union[int, List[int]]:
    """Limita los usuarios consultados a uno mismo y a los que current_user gestiona."""
    allowed = {current_user.UserID} | set(current_user.get_manageable_users_ids(db))
    if user_id is None:
        return sorted(allowed)
    if isinstance(user_id, list):
        ids = [uid for uid in user_id if uid in allowed]
        if ids or not user_id:
            return ids
    elif user_id in allowed:
        return user_id
    raise HTTPException(status_code=403, detail="No tienes permiso para consultar las horas de este usuario")


@router.get("/app-data/", response_model=AppDataResponse)
def get_app_data(db: SessionDep, user: Users = Depends(get_current_user)):
    """
    Return all necessary application data in a single call:
    - User data including profile, departments, current worklog
    - Absence types for worklog pauses
    - Any other app configuration data
    """
    return AppDataResponse.load_app_data(db, user)


def change_user_state(user_id: int, db: Session, deactivate: bool = True) -> UserResponse:
    log = logging.getLogger(__name__)
    log.debug(f"{'Deactivating' if deactivate else 'Activating'} user by id {user_id}")
    model = Users.get(db, user_id)
    if not model:
        raise HTTPException(status_code=404, detail="User not found")

    if deactivate:
        model.deactivate(db)
        log.debug(f"User by id {user_id} deactivated")
    else:
        model.activate(db)
        log.debug(f"User by id {user_id} activated")

    return UserResponse(user=model,
                        detail=model.details,
                        address=model.address,
                        picture=model.picture.load_bytes() if model.picture else UserPicture(UserID=model.UserID).create(db).load_bytes())

@router.delete("/{user_id}/", response_model=UserResponse)
def delete_user_by_id(user_id: int, db: SessionDep,
                      current_user: Users = Depends(require_permission("manage:Users"))):
    target = _get_managed_user(db, current_user, user_id)
    if _is_full_admin(target.permissions) and not _is_full_admin(current_user.permissions):
        raise HTTPException(status_code=403, detail="No tienes permiso para dar de baja a un administrador")
    return change_user_state(user_id, db, True)

@router.post("/activate/{user_id}/", response_model=UserResponse)
def activate_user_by_id(user_id: int, db: SessionDep,
                        current_user: Users = Depends(require_permission("manage:Users"))):
    _get_managed_user(db, current_user, user_id)
    return change_user_state(user_id, db, False)

@router.get("/", response_model=UsersList)
def get_users(db: SessionDep,
              params: PaginationDep,
              filters: UsersFiltersDep,
              current_user: Users = Depends(require_permission("view:All")),
              ) -> UsersList:
    params.order = desc if params.order == "desc" else asc
    return Users.list(db, params, filters)

@router.post("/", response_model=UserCompleteResponse)
def create_user(db: SessionDep,
                user: UserCreation,
                current_user: Users = Depends(require_permission("manage:Users")),
                ):
    _check_role_assignment(db, current_user, user.detail.RoleName)
    return user.create(db)

@router.put("/", response_model=UserCompleteResponse)
def update_user(db: SessionDep, user: UserUpdate, current_user: Users = Depends(get_current_user)):
    """
    Cada usuario puede editar su propio perfil. Para editar a otros hace falta manage:Users
    y que estén en su ámbito. El rol, el email de acceso, los departamentos y la supervisión
    solo los cambia quien tiene manage:Users.
    """
    can_manage = current_user.has_permission("manage:Users")
    if user.UserID == current_user.UserID:
        target = current_user
    elif can_manage:
        target = _get_managed_user(db, current_user, user.UserID)
    else:
        raise HTTPException(status_code=403, detail="No tienes permiso para editar a este usuario")

    detail = user.detail
    new_email = detail is not None and detail.Email is not None and detail.Email != target.Email
    if not can_manage and detail is not None and (
            new_email or detail.RoleName or detail.Departments or detail.SupervisorEmails
            or detail.SubordinatesEmails or detail.ScheduleName):
        raise HTTPException(status_code=403,
                            detail="No tienes permiso para cambiar el email, el rol, los departamentos ni la supervisión")

    # Quien no es administrador no puede hacerse con la cuenta de uno.
    if (user.Password or new_email or (detail is not None and detail.RoleName)) \
            and target.UserID != current_user.UserID \
            and _is_full_admin(target.permissions) and not _is_full_admin(current_user.permissions):
        raise HTTPException(status_code=403, detail="No tienes permiso para cambiar el acceso de un administrador")
    if detail is not None:
        _check_role_assignment(db, current_user, detail.RoleName)

    return user.update_user(db)



@router.get("/week-balance/", response_model=UserWeekHoursBalance)
def get_week_balance(db: SessionDep,
                     user: Users = Depends(get_current_user),
                     wn: int = Query(default_factory=lambda: datetime.datetime.now().isocalendar()[1], alias="week_number"),
                     yn: int = Query(default_factory=lambda: datetime.datetime.now().isocalendar()[0], alias="year_number"),
                     ):
    return UserWeekHoursBalance.get(db, user.UserID, wn, yn) or UserWeekHoursBalance(UserID=user.UserID, WeekNumber=wn, Year=yn)

@router.get("/month-balance/", response_model=Sequence[UserWeekHoursBalance])
def get_month_balance(db: SessionDep,
                      user: Users = Depends(get_current_user),
                      mn: int = Query(default_factory=lambda: datetime.datetime.now().month, alias="month_number"),
                      yn: int = Query(default_factory=lambda: datetime.datetime.now().year, alias="year_number"),
                      ):
    return UserWeekHoursBalance.get_several(db, user.UserID, UserWeekHoursBalance.get_week_numbers(yn, mn), yn)


@router.get("/total-balance/", response_model=UserTotalHoursBalance)
def get_total_balance(db: SessionDep, user: Users = Depends(get_current_user)):
    return UserTotalHoursBalance(UserID=user.UserID).create(db)

@router.get("/worked_hours/", response_model=List[UserWorkedHoursResponse])
def get_worked_hours(db: SessionDep, 
                     user: Users = Depends(get_current_user),
                     start_date: PastDate = Query(),
                     end_date: PastDate = Query(),
                     user_id: Optional[str] = Query(None, ),
                     ):
    data = UsersWorkedHoursArgs(start_date=start_date,
                                end_date=end_date,
                                user_id=user_id)
    data.user_id = _restrict_user_ids(db, user, data.user_id)

    if data.start_date > data.end_date:
        raise HTTPException(status_code=400, detail="Start date must be before end date")
    res = UserWorkedHoursResponse.from_df(UserWeekHoursBalance.get_worked_hours_by_user(db, data.start_date, data.end_date, data.user_id))
    vac_df = WorkLogs.get_daily_vacation_hours(db, data.start_date, data.end_date, data.user_id)
    if not vac_df.empty:
        # Semanas antiguas que solo tenían vacaciones no tienen fila en UserWeekHoursBalance
        # (el trigger anterior no la creaba): sumar esas horas para no perderlas.
        uids = [int(u) for u in vac_df['UserID'].unique()]
        existing = {(int(u), int(w), int(y)) for u, w, y in db.exec(
            select(UserWeekHoursBalance.UserID, UserWeekHoursBalance.WeekNumber, UserWeekHoursBalance.Year)
            .where(UserWeekHoursBalance.UserID.in_(uids))).all()}
        by_user = {r.UserID: r for r in res}
        for _, row in vac_df.iterrows():
            uid = int(row.UserID)
            # Misma clave que el trigger: semana ISO + año natural
            if (uid, row.Day.isocalendar().week, row.Day.year) in existing:
                continue
            if uid not in by_user:
                by_user[uid] = UserWorkedHoursResponse(UserID=uid)
                res.append(by_user[uid])
            by_user[uid].PausedCountedHours += float(row.VacationHours)
    return apply_vacations(res, vac_df)


@router.get("/worked_hours/detailed/", response_model=List[UserWorkedHoursDetailedResponse])
def get_detailed_worked_hours(db: SessionDep,
                          user: Users = Depends(get_current_user),
                          start_date: PastDate = Query(),
                          end_date: PastDate = Query(),
                          user_id: Optional[str] = Query(None, ),
                          period: Optional[WorkedHoursPeriods] = Query(WorkedHoursPeriods.day),
                          ):
    log: logging.Logger = logging.getLogger(__name__)
    data = UsersWorkedHoursDetailedArgs(start_date=start_date,
                                end_date=end_date,
                                user_id=user_id,
                                period=period)
    data.user_id = _restrict_user_ids(db, user, data.user_id)

    if data.start_date > data.end_date:
        raise HTTPException(status_code=400, detail="Start date must be before end date")

    log.debug(
        f"Requested worked hours detailed report from {data.start_date} to {data.end_date} with period {data.period} of {data.user_id}")
    res = None
    if data.period == WorkedHoursPeriods.week:
        res = UserWorkedHoursDetailedResponse.from_df(
            UserWeekHoursBalance.get_weekly_worked_hours_by_user(db, data.start_date, data.end_date, data.user_id),
            period=data.period
        )
    elif data.period == WorkedHoursPeriods.month:
        res = UserWorkedHoursDetailedResponse.from_df(
            WorkLogs.get_monthly_worked_hours_by_user(db, data.start_date, data.end_date, data.user_id),
            period = data.period
        )
    else:
        res = UserWorkedHoursDetailedResponse.from_df(
            WorkLogs.get_daily_worked_hours(db, data.start_date, data.end_date, data.user_id),
            period=data.period
        )

    if isinstance(data.user_id, list):
        uids_seen = [x.UserID for x in res]
        for uid in data.user_id:
            if uid not in uids_seen:
                res.append(
                    UserWorkedHoursDetailedResponse(
                        UserID=uid,
                        WorkedHours=0,
                        PausedCountedHours=0,
                        PausedUncountedHours=0,
                        Period=data.period,
                        WorkedHoursDetailed=[]
                    )
                )

    vac_df = WorkLogs.get_daily_vacation_hours(db, data.start_date, data.end_date, data.user_id)
    return apply_vacations(res, vac_df, data.period)




@router.get("/subordinates/", response_model=List[UsersWorkingSimple])
def get_subordinates(
    db: SessionDep,
    user: Users = Depends(get_current_user),
    include_inactive: bool = Query(False, description="Incluir empleados inactivos o con período expirado"),
):
    """
    Obtiene todos los usuarios que son subordinados del usuario actual según sus permisos.

    Por defecto solo devuelve empleados activos (IsInactive=False y con asignación de
    departamento vigente). Pasar include_inactive=true para incluir también los inactivos,
    útil para la pantalla de gestión de empleados.

    Los permisos determinan el alcance:
    - Subordinados directos: Siempre visibles (tabla Supervision)
    - view:OwnDepartment: Todos los miembros del departamento principal
    - view:SubDepartment: Todos los empleados de todos los subdepartamentos
    - view:FirstSubDepartment: Solo empleados del primer nivel de subdepartamentos
    - view:All: Todos los empleados
    """
    viewable_user_ids = user.get_viewable_users_ids(db)

    if user.UserID in viewable_user_ids:
        viewable_user_ids.remove(user.UserID)

    if not viewable_user_ids:
        return []

    latest_worklogs_subquery = (
        select(WorkLogs.UserID, func.max(WorkLogs.WorkLogID).label("latest_worklog_id"))
        .group_by(WorkLogs.UserID)
        .subquery()
    )

    today = datetime.date.today()

    # Condición de JOIN con UserDepartments según el modo solicitado
    if include_inactive:
        # Modo admin: JOIN simple por usuario + primario, sin filtrar por período
        dept_join_cond = and_(
            UserDepartments.UserID == Users.UserID,
            UserDepartments.IsPrimary == True,
        )
    else:
        # Modo operacional: solo asignaciones vigentes a día de hoy
        dept_join_cond = and_(
            UserDepartments.UserID == Users.UserID,
            UserDepartments.IsPrimary == True,
            UserDepartments.AssignedDate <= today,
            or_(
                UserDepartments.DeAssignedDate == None,
                UserDepartments.DeAssignedDate > today,
            ),
        )

    q = (
        select(Users.UserID, UserDetail.FirstName, UserDetail.LastName1, UserDetail.LastName2,
               Users.Email, Users.IsInactive, UserDetail.ContractWeeklyHours,
               UserDepartments.DeptID.label("DeptID"),
               case((WorkLogs.IsFinished == False, True), else_=False).label("IsWorking"),
               UserDetail.JobTitle.label("Role"),
               WorkLogs.LogDate.label("LastWorkingDate"))
        .join(UserDetail, UserDetail.UserID == Users.UserID)
        .join(UserDepartments, dept_join_cond)
        .outerjoin(latest_worklogs_subquery, latest_worklogs_subquery.c.UserID == Users.UserID)
        .outerjoin(WorkLogs, and_(
            WorkLogs.UserID == Users.UserID,
            WorkLogs.WorkLogID == latest_worklogs_subquery.c.latest_worklog_id
        ))
        .where(Users.UserID.in_(list(viewable_user_ids)))
    )

    if not include_inactive:
        q = q.where(Users.IsInactive == False)

    # Activos primero, luego inactivos; dentro de cada grupo orden alfabético
    q = q.order_by(Users.IsInactive.asc(), UserDetail.FirstName, UserDetail.LastName1)

    res = db.exec(q).all()
    seen = set()
    return [UsersWorkingSimple(
        UserID=row.UserID,
        FirstName=row.FirstName,
        LastName1=row.LastName1,
        LastName2=row.LastName2,
        Email=row.Email,
        ContractWeeklyHours=row.ContractWeeklyHours,
        Depts=[UserDepartmentAssignment.from_user_department(x) for x in Users.get(db,row.UserID).departments],
        IsWorking=row.IsWorking,
        Role=row.Role,
        LastWorkingDate=row.LastWorkingDate,
        IsInactive=row.IsInactive
    ) for row in res if row.UserID not in seen and not seen.add(row.UserID)]

@router.get("/{user_id}/", response_model=UserCompleteResponse)
@router.get("/me/", response_model=UserCompleteResponse)
def get_user_by_id(db: SessionDep,
                   user: Users = Depends(get_current_user),
                   user_id: Optional[int] = None,
                   ):
    user_id = user_id or user.UserID
    log = logging.getLogger(__name__)
    log.debug(f"Getting user by id {user_id}")
    model = user if user_id == user.UserID else _get_managed_user(db, user, user_id)
    log.debug(f"User by id {user_id} obtained")
    return UserCompleteResponse.from_users(db, model)
