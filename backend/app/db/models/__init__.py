"""SQLAlchemy ORM models (one module per aggregate).

Every model module must be imported here so that ``Base.metadata`` is complete
when Alembic autogenerates or checks migrations.
"""

from app.db.models.dataset import Dataset, DatasetVersion
from app.db.models.job import Job
from app.db.models.ml_model import MLModel
from app.db.models.user import User

__all__ = ["Dataset", "DatasetVersion", "Job", "MLModel", "User"]
