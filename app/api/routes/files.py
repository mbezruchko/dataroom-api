import os
import uuid
import shutil
from typing import List
from fastapi import APIRouter, UploadFile, File as FastAPIFile, HTTPException, status, Form
from sqlalchemy import select
from sqlalchemy.orm import selectinload
from app.api.dependencies import SessionDep, SessionGuidDep, check_workspace_access
from app.models.file import File
from app.models.folder import Folder
from app.schemas.file import FileResponse, FileUpdate, FileFavoriteToggle
from app.core.config import settings
from app.models.workspace import Workspace
from fastapi.responses import FileResponse as FastAPIFileResponse

router = APIRouter(prefix="/files", tags=["files"])

async def _get_unique_file_name(
    db,
    name: str,
    folder_id: int | None,
    workspace_id: int,
    exclude_id: int | None = None,
) -> str:
    # Separate name and extension
    base_name, extension = os.path.splitext(name)
    
    q = select(File.name).where(
        File.name.ilike(f"{base_name}%"),
        File.folder_id == folder_id,
        File.workspace_id == workspace_id,
        File.is_deleted == False
    )
    if exclude_id is not None:
        q = q.where(File.id != exclude_id)

    existing = {n.lower() for n in await db.scalars(q)}

    if name.lower() not in existing:
        return name

    counter = 1
    while True:
        # candidate name with counter before extension
        candidate = f"{base_name} ({counter}){extension}"
        if candidate.lower() not in existing:
            return candidate
        counter += 1

@router.get("", response_model=List[FileResponse])
async def list_files(
    db: SessionDep, 
    session_guid: SessionGuidDep,
    folder_id: int | None = None, 
    workspace_guid: str | None = None
):
    query = select(File).where(File.is_deleted == False)
    
    if workspace_guid:
        res = await db.execute(select(Workspace).where(Workspace.guid == workspace_guid))
        workspace = res.scalar_one_or_none()
        if not workspace:
            raise HTTPException(status_code=404, detail="Workspace not found")
        
        await check_workspace_access(workspace, session_guid)
        query = query.where(File.workspace_id == workspace.id)

    if folder_id is None:
        query = query.where(File.folder_id == None)
    else:
        query = query.where(File.folder_id == folder_id)
    result = await db.execute(query)
    return result.scalars().all()


@router.post("/upload", response_model=List[FileResponse], status_code=status.HTTP_201_CREATED)
async def upload_files(
    db: SessionDep,
    session_guid: SessionGuidDep,
    files: List[UploadFile] = FastAPIFile(...),
    folder_guid: str | None = Form(None),
    workspace_guid: str | None = Form(None)
):  
    if workspace_guid:
        res = await db.execute(select(Workspace).where(Workspace.guid == workspace_guid))
        workspace = res.scalar_one_or_none()
        if not workspace:
            raise HTTPException(status_code=404, detail="Workspace not found")
        await check_workspace_access(workspace, session_guid)
        workspace_id = workspace.id
    else:
        query = select(Workspace)
        if session_guid:
            query = query.where(Workspace.session_guid == session_guid)
        
        res = await db.execute(query.limit(1))
        workspace = res.scalar_one_or_none()
        
        if not workspace:
            workspace = Workspace(
                name="Default Workspace",
                session_guid=session_guid
            )
            db.add(workspace)
            await db.flush()
        workspace_id = workspace.id

    folder_id = None
    if folder_guid:
        res = await db.execute(select(Folder).where(Folder.guid == folder_guid))
        folder = res.scalar_one_or_none()
        if not folder:
            raise HTTPException(status_code=404, detail="Folder not found")
        folder_id = folder.id

    uploaded_files = []
    
    os.makedirs(settings.STORAGE_PATH, exist_ok=True)

    for file in files:
        # Get unique name if already exists
        unique_name = await _get_unique_file_name(
            db,
            file.filename,
            folder_id, 
            workspace_id
        )
        
        file_guid = str(uuid.uuid4())
        file_extension = os.path.splitext(file.filename)[1]
        storage_filename = f"{file_guid}{file_extension}"
        storage_path = os.path.join(settings.STORAGE_PATH, storage_filename)

        with open(storage_path, "wb") as buffer:
            shutil.copyfileobj(file.file, buffer)

        new_file = File(
            guid=file_guid,
            name=unique_name,
            size=os.path.getsize(storage_path),
            storage_path=storage_path,
            folder_id=folder_id,
            workspace_id=workspace_id
        )
        db.add(new_file)
        uploaded_files.append(new_file)

    await db.commit()
    for f in uploaded_files:
        await db.refresh(f)
        
    return uploaded_files

@router.get("/{guid}/download")
async def download_file(
    guid: str,
    db: SessionDep,
    session_guid: SessionGuidDep
):
    result = await db.execute(
        select(File)
        .options(selectinload(File.workspace))
        .where(File.guid == guid)
    )
    file = result.scalar_one_or_none()
    if not file:
        raise HTTPException(status_code=404, detail="File not found")
    
    await check_workspace_access(file.workspace, session_guid)

    if not os.path.exists(file.storage_path):
        raise HTTPException(status_code=404, detail="Physical file not found")
    
    return FastAPIFileResponse(
        path=file.storage_path,
        filename=file.name,
        media_type="application/pdf"
    )

@router.patch("/{guid}", response_model=FileResponse)
async def update_file(
    guid: str,
    file_in: FileUpdate, 
    db: SessionDep,
    session_guid: SessionGuidDep
):
    result = await db.execute(
        select(File)
        .options(selectinload(File.workspace))
        .where(File.guid == guid)
    )
    file = result.scalar_one_or_none()
    if not file:
        raise HTTPException(status_code=404, detail="File not found")
    
    await check_workspace_access(file.workspace, session_guid)

    if file_in.name is not None:
        file.name = await _get_unique_file_name(
            db,
            file_in.name,
            file.folder_id,
            file.workspace_id,
            exclude_id=file.id
        )
    await db.commit()
    await db.refresh(file)
    return file

@router.patch("/{guid}/favorite", response_model=FileResponse)
async def toggle_favorite(
    guid: str,
    favorite_in: FileFavoriteToggle, 
    db: SessionDep,
    session_guid: SessionGuidDep
):
    result = await db.execute(
        select(File)
        .options(selectinload(File.workspace))
        .where(File.guid == guid)
    )
    file = result.scalar_one_or_none()
    if not file:
        raise HTTPException(status_code=404, detail="File not found")
    
    await check_workspace_access(file.workspace, session_guid)

    file.is_favorite = favorite_in.is_favorite
    await db.commit()
    await db.refresh(file)
    return file

@router.delete("/{guid}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_file(
    guid: str,
    db: SessionDep,
    session_guid: SessionGuidDep
):
    result = await db.execute(
        select(File)
        .options(selectinload(File.workspace))
        .where(File.guid == guid)
    )
    file = result.scalar_one_or_none()
    if not file:
        raise HTTPException(status_code=404, detail="File not found")
    
    await check_workspace_access(file.workspace, session_guid)

    file.is_deleted = True
    await db.commit()
    return

@router.delete("/{guid}/permanent", status_code=status.HTTP_204_NO_CONTENT)
async def permanent_delete_file(
    guid: str,
    db: SessionDep,
    session_guid: SessionGuidDep
):
    result = await db.execute(
        select(File)
        .options(selectinload(File.workspace))
        .where(File.guid == guid)
    )
    file = result.scalar_one_or_none()
    if not file:
        raise HTTPException(status_code=404, detail="File not found")
    
    await check_workspace_access(file.workspace, session_guid)

    storage_path = file.storage_path
    await db.delete(file)
    await db.commit()

    if os.path.exists(storage_path):
        try:
            os.remove(storage_path)
        except OSError as e:
            print(f"Error deleting physical file {storage_path}: {e}")
    return

@router.post("/{guid}/restore", response_model=FileResponse)
async def restore_file(
    guid: str,
    db: SessionDep,
    session_guid: SessionGuidDep
):
    result = await db.execute(
        select(File)
        .options(selectinload(File.workspace))
        .where(File.guid == guid)
    )
    file = result.scalar_one_or_none()
    if not file:
        raise HTTPException(status_code=404, detail="File not found")
    
    await check_workspace_access(file.workspace, session_guid)

    file.is_deleted = False
    await db.commit()
    await db.refresh(file)
    return file