from sqlalchemy import Column, Integer, String, Boolean, Text, JSON
from database import Base

class User(Base):
    __tablename__ = "users"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, index=True)
    email = Column(String, unique=True, index=True)
    profile_image = Column(String, nullable=True)
    
    # Premium & Points
    is_premium = Column(Boolean, default=False)
    subscription_plan = Column(String, default="Free User")
    reward_points = Column(Integer, default=0)
    
    # NEW: Stats & History (ताकि डाउनलोड्स सेव रहें)
    downloads_count = Column(Integer, default=0)
    purchased_items = Column(JSON, default=list)


class Content(Base):
    __tablename__ = "contents"

    id = Column(Integer, primary_key=True, index=True)
    title = Column(String, index=True)          # जैसे: "Theory of Computation"
    content_type = Column(String)               # "Note" या "Book"
    category = Column(String, index=True)       # जैसे: "Computer Science"
    pdf_url = Column(String)                    
    is_locked = Column(Boolean, default=True)   # प्रीमियम के लिए True


class NoteFile(Base):
    __tablename__ = "note_files"

    id = Column(Integer, primary_key=True, index=True)
    title = Column(String, index=True)
    subject = Column(String)     # जैसे: "Engineering"
    category = Column(String)    # जैसे: "Computer Science"
    file_path = Column(String)   # सर्वर पर PDF कहाँ सेव है
    file_size = Column(String)
    price = Column(Integer, default=19)
    uploaded_by = Column(String, default="Admin")


# NEW: Book Library के लिए
class BookFile(Base):
    __tablename__ = "book_files"

    id = Column(Integer, primary_key=True, index=True)
    title = Column(String, index=True)
    category = Column(String)       # जैसे: Psychology, Self Growth
    thumbnail_path = Column(String) # बुक का कवर इमेज
    file_path = Column(String)      # बुक की PDF
    file_size = Column(String)
    price = Column(Integer, default=19) 
    uploaded_by = Column(String, default="Admin")
    author = Column(String, default="", nullable=True)
    description = Column(Text, default="", nullable=True)

# For free notes and premium notes

    from sqlalchemy import Column, Integer, String, Boolean
# Agar pehle se Base import hai toh theek hai, warna database.py se import kar lena

class Note(Base):
    __tablename__ = "notes"  # (tumhari file mein jo bhi naam likha ho, use mat badalna)

    id = Column(Integer, primary_key=True, index=True)
    title = Column(String)
    branch = Column(String)
    is_premium = Column(Boolean, default=False)
    pages = Column(Integer, default=0)
    price = Column(Integer, default=0) 
    thumbnail_path = Column(String, nullable=True)         # <-- YE LINE YAHAN ADD KARO
    file_size = Column(String)
    pdf_link = Column(String)